"""One reviewed ticket, three independent grants. No generic configuration replay."""

import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from ipaddress import ip_address

from netops_inventory.model import Device, Facts, load

from . import backup, change, collectors, netbox
from .catalog import definition


@dataclass(frozen=True)
class Request:
    ticket: str
    device: Device
    serial: str
    management_interface: str
    engine_id: int
    credential_id: int | None = None
    previous_hostname: str | None = None
    node_id: int | None = None


def read(path, devices, library):
    spec = load(path)
    target = spec.pop("device")
    device = Device(**target, source_id=None)
    order = Request(device=device, **spec)
    if not re.fullmatch(r"CHG-[0-9]+", order.ticket) or order.ticket != path.stem:
        raise ValueError("ticket and filename must match")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,63}", order.serial):
        raise ValueError("pin the hardware serial")
    if device.platform not in {*change.NETWORK_OS, "panos", "ion"}:
        raise ValueError("wireless assets have a separate admission process")
    ip = ip_address(device.address)
    if ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        raise ValueError("invalid management endpoint")
    for key in ("engine_id", "credential_id", "node_id"):
        value = getattr(order, key)
        if value is None and key != "engine_id":
            continue
        if type(value) is not int or not 1 <= value <= 2147483647:
            raise ValueError("expected a positive SWIS identifier")
    if order.previous_hostname is not None:
        if device.platform not in change.NETWORK_OS or not all(
            re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]{0,30}", host)
            for host in (device.name, order.previous_hostname)
        ):
            raise ValueError("invalid or unsupported hostname provision")
    hardware = definition(library, device, Facts(device.model, order.serial, "planned"))
    management = {i["name"] for i in hardware.get("interfaces", []) if i.get("mgmt_only")}
    if order.management_interface not in (management or {"mgmt-logical"}):
        raise ValueError("expected approved management interface")
    for other in devices:
        if other.name == device.name:
            ports = {"transit_ports": other.transit_ports}  # documented cabling, not part of a ticket
            if asdict(other) != asdict(device) | ports | {"source_id": str(order.node_id)}:
                raise ValueError("existing inventory requires an exact reviewed NodeID and identity")
        elif (
            other.address == device.address
            or other.source_id == str(order.node_id)
            or device.element_id
            and other.element_id == device.element_id
        ):
            raise ValueError("inventory ownership conflict")
    return order, hardware


def _reference(api, resource, slug):
    obj = api.one("dcim/" + resource, slug=slug)
    if not obj or obj["slug"] != slug:
        raise ValueError("missing approved NetBox prerequisite")
    return obj


def registration(api, order, hardware):
    device = order.device
    model = _reference(api, "device-types", hardware["slug"])
    if model["model"] != device.model or model["manufacturer"]["name"] != hardware["manufacturer"]:
        raise ValueError("unexpected device type")
    body = {
        "name": device.name,
        "serial": order.serial,
        "status": "planned",
        "device_type": model["id"],
    }
    for field, resource in (("site", "sites"), ("platform", "platforms"), ("role", "device-roles")):
        body[field] = _reference(api, resource, getattr(device, field))["id"]
    previous = api.one("dcim/devices", serial=order.serial)
    if previous and previous["name"] != device.name:
        raise ValueError("serial already owned")
    interface = order.management_interface
    logical = interface == "mgmt-logical"
    if not logical:
        template = api.one("dcim/interface-templates", device_type_id=model["id"], name=interface)
        if not template or not template["mgmt_only"]:
            raise ValueError("review management interface template first")
    obj = api.ensure("dcim/devices", body, name=device.name)
    if obj["id"] > 0:
        if obj["status"]["value"] not in {"planned", "active"} or obj.get("tenant"):
            raise ValueError("unsupported lifecycle or tenant")
        port = api.one("dcim/interfaces", device_id=obj["id"], name=interface)
    else:
        port = None
    if not port and logical:
        port = api.write(
            "POST",
            "dcim/interfaces",
            {"device": obj["id"], "name": interface, "type": "virtual", "mgmt_only": True},
        )
    if port:
        if not port["mgmt_only"] or port.get("vrf"):
            raise ValueError("expected global management port")
        iid = port["id"]
    elif obj["id"] < 0:
        iid = obj["id"]
    else:
        raise ValueError("missing management interface")
    ip = api.one("ipam/ip-addresses", address=device.address)
    if ip and (ip.get("vrf") or ip.get("tenant")):
        raise ValueError("non-global management address")
    api.management(obj, device.address, iid)
    return {
        "stage": "register",
        "request": asdict(order),
        "url": api.url,
        "model": model["id"],
        "device_id": obj["id"],
        "actions": api.actions,
    }


def register(order, hardware, approval):
    plan = registration(netbox.NetBox(), order, hardware)
    if not approval:
        return {"plan": plan, "sha256": change.digest(plan)}
    change.authorize(plan, approval)
    if not plan["actions"]:
        return {"status": "already converged", "netbox_id": plan["device_id"]}
    if registration(netbox.NetBox(), order, hardware) != plan:
        raise ValueError("NetBox state changed after approval; replan")
    registration(netbox.NetBox(True), order, hardware)
    final = registration(netbox.NetBox(), order, hardware)
    if final["actions"]:
        raise RuntimeError("incomplete NetBox registration")
    return {"netbox_id": final["device_id"], "status": "registration verified"}


def admission(order, hardware, tag):
    api = netbox.NetBox()
    registration_plan = registration(api, order, hardware)
    if registration_plan["actions"]:
        raise ValueError("incomplete NetBox record")
    row = api.api("GET", f"dcim/devices/{registration_plan['device_id']}")
    if row["status"]["value"] != "active" or tag not in {t["slug"] for t in row["tags"]}:
        raise ValueError("missing explicit NetBox approval")
    return {"netbox": api.url, "netbox_id": row["id"], "tag": tag}


def _hostname(config):
    return collectors.field(
        r'^hostname[ \t]+"?([a-zA-Z][a-zA-Z0-9-]{0,30})"?[ \t]*\r?$', config.decode()
    )


def identity(order, hardware, library, approval, raw=None, *, verify=False):
    """Gate one hostname change; return Ansible vars. With an approval also archive the old config."""

    device = order.device
    if not order.previous_hostname:
        raise ValueError("no approved identity change")
    if raw is None:
        return {"target": change.target(device)}
    authority = admission(order, hardware, "identity-approved")

    def observe():
        facts, config = change.observed(device, raw)
        definition(library, device, facts)
        if facts.serial != order.serial:
            raise ValueError("wrong chassis")
        return _hostname(config), config

    current, config = observe()
    if verify:
        if current != device.name:
            raise RuntimeError("hostname verification failed; reconcile running configuration")
        return {"status": "verified running hostname", "ticket": order.ticket}
    if current not in {order.previous_hostname, device.name}:
        raise ValueError("unexpected running hostname")
    desired = f'hostname "{device.name}"' if device.platform == "aos" else f"hostname {device.name}"
    plan = {
        "stage": "identity",
        **authority,
        "request": asdict(order),
        "before": current,
        "commands": [] if current == device.name else [desired],
    }
    revision = None
    if approval:
        change.authorize(plan, approval)
        if plan["commands"]:
            revision = backup.save(device, config)
            if admission(order, hardware, "identity-approved") != authority:
                raise ValueError("approval or identity changed during backup")
    return {
        "sha256": change.digest(plan),
        "plan": plan,
        "converged": not plan["commands"],
        "config_sha256": sha256(config).hexdigest(),
        "backup": revision,
        "write": {
            "asset": device.name,
            "ticket": order.ticket,
            "platform": device.platform,
            "hostname": device.name,
            "lines": plan["commands"],
        },
    }


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    from netops_inventory.model import inventory

    parser = argparse.ArgumentParser(description="Check a staged ticket offline")
    parser.add_argument("ticket", type=Path)
    parser.add_argument("--inventory", type=Path, help="also check that name and address are free")
    args = parser.parse_args()
    if isinstance(load(args.ticket).get("device"), dict):
        read(args.ticket, inventory(args.inventory) if args.inventory else [], Path("catalog"))
        print("Validated admission request", args.ticket.stem)
