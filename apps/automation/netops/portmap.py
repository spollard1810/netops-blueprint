"""Learned addresses are observations, not interface hardware addresses or physical links."""

import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from itertools import batched

from netops_inventory import netdisco
from netops_inventory.model import label, load

from . import bootstrap, change, collectors

FIELDS = {
    "nd_macs": ("Learned MACs and VLANs", "longtext"),
    "nd_polled": ("Last published MAC change (UTC hour)", "datetime"),
}


def schema(api):
    create = []
    for name, (title, kind) in FIELDS.items():
        field = api.one("extras/custom-fields", name=name)
        if not field:
            body = {
                "name": name,
                "label": title,
                "type": kind,
                "object_types": ["dcim.interface"],
                "group_name": "Network diagnostics",
                "ui_visible": "if-set",
                "is_cloneable": False,
            }
            if kind == "longtext":
                body.update(search_weight=500, filter_logic="loose")
            create.append(body)
        elif (
            field["type"]["value"] != kind
            or field["object_types"] != ["dcim.interface"]
            or field["status"]["value"] != "active"
        ):
            raise ValueError("conflicting interface field")
    return {"url": api.url, "create": create}


def scope(path, devices):
    cfg = load(path)
    if set(cfg) != {"site", "switches"} or not cfg["switches"]:
        raise ValueError("expected a site and explicit switch map")
    if cfg["site"] != path.stem:
        raise ValueError("port scope must match site filename")
    targets = {d.name: d for d in devices if d.site == cfg["site"]}
    for name, entry in cfg["switches"].items():
        device = targets[name]
        if (
            device.platform not in collectors.DRIVERS
            or device.role not in {"access", "leaf", "distribution", "core"}
            or set(entry) != {"serial", "ports"}
            or not entry["ports"]
        ):
            raise ValueError("expected approved switch and endpoint ports")
        label(entry["serial"])
        ports = entry["ports"]
        if len(set(ports.values())) != len(ports):
            raise ValueError("duplicate NetBox port mapping")
        for port in (*ports, *ports.values()):
            if label(port, 64) != port or port in device.transit_ports:
                raise ValueError("transit or ambiguous port")
    return cfg


def snapshot(device, pin):
    zone = os.getenv("NETDISCO_TIMEZONE", "UTC")
    rows = netdisco.query(
        """SELECT d.serial, d.last_macsuck AT TIME ZONE %s AS polled, p.port, p.remote_ip,
                  n.mac::text AS mac, n.vlan, n.time_last AT TIME ZONE %s AS seen
           FROM device d JOIN device_port p ON p.ip=d.ip
           LEFT JOIN node n ON n.switch=p.ip AND n.port=p.port AND n.active IS TRUE
           WHERE d.ip=%s::inet AND p.port=ANY(%s::text[])""",
        (zone, zone, device.address, list(pin["ports"])),
    )
    return bindings(pin, rows, datetime.now(UTC))


def bindings(pin, rows, now):
    cutoff = now - timedelta(seconds=int(os.getenv("MAC_MAX_AGE", "900")))
    ports = pin["ports"]
    if not rows or {r["port"] for r in rows} != set(ports):
        raise ValueError("incomplete switch walk")
    polled = rows[0]["polled"]
    if not polled or not cutoff <= polled <= now:
        raise ValueError("missing, stale or future switch walk")
    learned = defaultdict(set)
    for row in rows:
        if row["serial"] != pin["serial"] or row["polled"] != polled or row["remote_ip"]:
            raise ValueError("changed switch identity or topology neighbor on endpoint port")
        if row["mac"] is None:
            continue
        if not row["seen"] or row["seen"] > now:
            raise ValueError("invalid observation time")
        if row["seen"] < cutoff:
            continue
        mac = netdisco.mac(row["mac"])
        vlan = str(row["vlan"] if row["vlan"] is not None else "unknown")
        if vlan != "unknown" and not (vlan.isdecimal() and 0 <= int(vlan) <= 4095):
            raise ValueError("invalid observed VLAN")
        learned[row["port"]].add(f"{mac} / VLAN {vlan}")
        if len(learned[row["port"]]) > 64:
            raise ValueError("review possible uplink before publication")
    return polled.replace(minute=0, second=0, microsecond=0).isoformat(), {
        name: "\n".join(sorted(learned[port])) or None for port, name in ports.items()
    }


def plan(api, device, pin):
    if schema(api)["create"]:
        raise ValueError("install interface fields first")
    switch = api.one("dcim/devices", name=device.name, site=device.site)
    bootstrap.check_admission(device, pin, switch)
    polled, mappings = snapshot(device, pin)
    updates = []
    for batch in batched(sorted(mappings), 50):
        page = api.api(
            "GET",
            "dcim/interfaces",
            params={
                "device_id": switch["id"],
                "name": list(batch),
                "fields": "id,name,device,custom_fields",
                "limit": len(batch),
            },
        )
        rows = {row["name"]: row for row in page["results"]}
        if page["next"] or page["count"] != len(batch) or set(rows) != set(batch):
            raise ValueError("incomplete NetBox interface list")
        for name in batch:
            row = rows[name]
            old = row["custom_fields"]
            previous = old.get("nd_polled")
            if row["device"]["id"] != switch["id"] or (
                previous and datetime.fromisoformat(previous) > datetime.fromisoformat(polled)
            ):
                raise ValueError("interface owner or snapshot changed")
            if old.get("nd_macs") != mappings[name]:
                updates.append(
                    {
                        "id": row["id"],
                        "name": name,
                        "before": old.get("nd_macs"),
                        "custom_fields": {"nd_macs": mappings[name], "nd_polled": polled},
                    }
                )
    return {"url": api.url, "device": device.name, "id": switch["id"], "pin": pin, "updates": updates}


def publish(api, document, approval):
    change.authorize(document, approval)
    if "create" in document:
        if document["create"]:
            api.api("POST", "extras/custom-fields", json=document["create"])
        return len(document["create"])
    for batch in batched(document["updates"], 50):
        payload = [{"id": item["id"], "custom_fields": item["custom_fields"]} for item in batch]
        result = api.api("PATCH", "dcim/interfaces", json=payload)
        actual = {row["id"]: row["custom_fields"] for row in result}
        for item in payload:
            values = actual[item["id"]]
            desired = item["custom_fields"]
            if values["nd_macs"] != desired["nd_macs"] or datetime.fromisoformat(
                values["nd_polled"]
            ) != datetime.fromisoformat(desired["nd_polled"]):
                raise RuntimeError("interface observation verification failed")
    return len(document["updates"])
