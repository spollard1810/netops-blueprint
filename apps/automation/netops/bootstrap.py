"""Incremental MAC notifications on already managed brownfield switches only."""

import re
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from ipaddress import ip_address, ip_interface

from netops_inventory.model import Facts, identifier, label, load

from . import change, collectors, refresh
from .catalog import definition
from .netbox import NetBox

# Only positive commands; receiver and credential provisioning belongs to the existing NMS policy.
PROFILES = {
    "ios": (
        ("snmp-server enable traps mac-notification change", "mac address-table notification change"),
        ("snmp trap mac-notification change added", "snmp trap mac-notification change removed"),
    ),
    "aoscx": (
        ("snmp-server trap mac-notify",),
        ("mac-notify traps learned", "mac-notify traps removed"),
    ),
}


def site(devices, path):
    policy = load(path)
    if set(policy) != {"site", "ticket", "mode", "receiver", "notify_user", "switches", "bridges"}:
        raise ValueError("unexpected site policy fields")
    name = identifier(policy["site"])
    if policy["mode"] not in ("rehearsal", "live") or not re.fullmatch(r"CHG-[0-9]+", policy["ticket"]):
        raise ValueError("expected mode and change ticket")
    address = ip_address(policy["receiver"])
    if (
        address.version != 4
        or str(address) != policy["receiver"]
        or not re.fullmatch("[a-zA-Z0-9_-]{1,32}", policy["notify_user"])
    ):
        raise ValueError("invalid receiver or user")
    inventory = {d.name: d for d in devices if d.site == name}
    targets = policy["switches"]
    if policy["mode"] == "live" and (
        address.is_loopback or address.is_unspecified or address.is_multicast or address.is_link_local
    ):
        raise ValueError("invalid destination")
    if not isinstance(targets, dict) or not isinstance(policy["bridges"], list):
        raise ValueError("expected a switch map and bridge list")
    if not targets or targets.keys() - inventory.keys():
        raise ValueError("unknown or out-of-site device")
    serials = set()
    cohorts = {}
    for key, pin in targets.items():
        device = inventory[key]
        if device.platform not in collectors.DRIVERS or device.role not in {
            "access",
            "core",
            "distribution",
            "leaf",
        }:
            raise ValueError(f"{key}: not a switch")
        if not {"serial", "version", "wave", "ports"} <= pin.keys() or pin.keys() - {
            "serial",
            "version",
            "wave",
            "ports",
            "gateway",
        }:
            raise ValueError("invalid membership fields")
        if (
            label(pin["serial"]) != pin["serial"]
            or pin["serial"] in serials
            or type(pin["wave"]) is not int
            or pin["wave"] < 0
            or type(pin.get("gateway", False)) is not bool
        ):
            raise ValueError("invalid serial, wave or gateway")
        serials.add(pin["serial"])
        ports = pin["ports"]
        if not isinstance(ports, list) or len(set(ports)) != len(ports):
            raise ValueError("expected distinct physical ports")
        cohort = (device.platform, device.model, label(pin["version"]))
        if ports:
            if device.platform not in PROFILES or device.role != "access" or pin.get("gateway"):
                raise ValueError("notification writes are access-only")
            for port in ports:
                if port in device.transit_ports or not re.fullmatch(
                    r"(?:FastEthernet|GigabitEthernet)\d+(?:/\d+){1,2}"
                    if device.platform == "ios"
                    else r"\d+/\d+/\d+",
                    port,
                ):
                    raise ValueError("invalid or transit interface")
            cohorts.setdefault(cohort, []).append(pin["wave"])
    counts = Counter(p["wave"] for p in targets.values())
    waves = counts.keys()
    if max(counts.values()) > 10:
        raise ValueError("split waves exceeding 10 members")
    if max(waves) > 999 or waves != set(range(max(waves) + 1)):
        raise ValueError("waves must start at zero and be contiguous")
    if any(group.count(0) != 1 for group in cohorts.values()):
        raise ValueError("one canary required per event platform, model and version")
    used = set()
    for bridge in policy["bridges"]:
        if bridge.keys() != {"near", "far", "portal", "point"}:
            raise ValueError("incomplete mesh path")
        for side in ("near", "far"):
            switch, port = bridge[side]
            if (
                switch not in targets
                or port not in inventory[switch].transit_ports
                or (switch, port) in used
            ):
                raise ValueError("bridge endpoints require distinct reviewed transit ports")
            used.add((switch, port))
        for ap in ("portal", "point"):
            node = identifier(bridge[ap])
            if (
                node in used
                or node in targets
                or (node in inventory and inventory[node].role != "mesh-" + ap)
            ):
                raise ValueError("mesh AP collision")
            used.add(node)
        if targets[bridge["far"][0]]["wave"] >= targets[bridge["near"][0]]["wave"]:
            raise ValueError("far switch must be verified in an earlier wave")
    return policy, inventory


def commands(device, pin, config, policy):
    if not pin["ports"]:
        return []
    ios = device.platform == "ios"
    text = config.decode()
    lines = {line.strip() for line in text.splitlines()}
    host = policy["receiver"]
    user = policy["notify_user"]
    expected = (
        f"snmp-server host {host} version 3 priv {user} mac-notification"
        if ios
        else f"snmp-server host {host} trap version v3 user {user}"
    )
    if expected not in lines:
        raise ValueError("review the existing SNMPv3 notification destination")
    # Enabling a global switch can activate other ports or send to other receivers.
    if any(line.startswith("snmp-server host ") and line != expected for line in lines):
        raise ValueError("review additional notification destinations")
    global_lines, port_lines = PROFILES[device.platform]
    operations = [line for line in global_lines if line not in lines]
    if operations:
        current = None
        for line in text.splitlines():
            if line and not line[0].isspace():
                current = line.removeprefix("interface ") if line.startswith("interface ") else None
            if (
                line.strip().startswith(("snmp trap mac-notification change", "mac-notify traps"))
                and current not in pin["ports"]
            ):
                raise ValueError("global activation would affect unapproved ports")
    for port in pin["ports"]:
        blocks = re.findall(
            rf"^interface {re.escape(port)}[ \t]*\n((?:[ \t][^\n]*(?:\n|$))*)", text, re.M
        )
        if len(blocks) != 1:
            raise ValueError("expected one physical interface block")
        block = {line.strip() for line in blocks[0].splitlines()}
        access = (
            "switchport mode access" in block
            if ios
            else any(re.fullmatch(r"vlan access \d+", line) for line in block)
        )
        if not access or any(
            line.startswith(
                (
                    "channel-group",
                    "lag ",
                    "vlan trunk",
                    "switchport trunk",
                    "switchport mode trunk",
                    "switchport mode dynamic",
                )
            )
            for line in block
        ):
            raise ValueError("target must be explicit standalone L2 access")
        missing = [
            cmd
            for cmd in port_lines
            if cmd not in block
            and not (
                not ios
                and any(
                    line.startswith("mac-notify traps ") and cmd.split()[-1] in line.split()[2:]
                    for line in block
                )
            )
        ]
        if missing:
            operations.extend([f"interface {port}", *missing, "exit"])
    return operations


def assessment(policy, inventory, facts, library):
    rows = []
    for name, d in inventory.items():
        pin = policy["switches"].get(name)
        if not pin:
            rows.append({"device": name, "action": "excluded"})
            continue
        check_identity(d, pin, Facts(**facts[name]), library)
        row = {"device": name, "wave": pin["wave"], "action": "poll-only"}
        if pin["ports"]:
            globals_, ports = PROFILES[d.platform]
            row.update(
                action="notification-candidate",
                template=[
                    *globals_,
                    *[cmd for p in pin["ports"] for cmd in (f"interface {p}", *ports, "exit")],
                ],
            )
        rows.append(row)
    return rows


def check_identity(device, pin, facts, library):
    if pin["serial"] != facts.serial or pin["version"] != facts.version:
        raise ValueError(f"{device.name}: identity or software changed")
    model = definition(library, device, facts)
    ports = {item["name"].replace("{vc_position:1}", "1") for item in model.get("interfaces", [])}
    if set(pin["ports"]) - ports:
        raise ValueError("port absent from approved model")


def admitted(device, pin, *, write=False):
    """An active asset is not in itself authorization to poll or change it."""
    row = NetBox().one("dcim/devices", name=device.name, site=device.site)
    check_admission(device, pin, row, write=write)


def check_admission(device, pin, row, *, write=False):
    required = {"netdisco-approved"}
    if write:
        required.add("mac-notify-approved")
    if (
        not row
        or row["name"] != device.name
        or row["serial"] != pin["serial"]
        or row["status"]["value"] != "active"
        or row["site"]["slug"] != device.site
        or row["role"]["slug"] != device.role
        or row["device_type"]["model"] != device.model
        or not required <= {tag["slug"] for tag in row["tags"]}
        or device.address
        not in {
            str(ip_interface(value["address"]).ip)
            for k in ("primary_ip4", "primary_ip6")
            if (value := row.get(k))
        }
    ):
        raise ValueError(f"{device.name}: NetBox identity or eligibility mismatch")


def _health(device, pin):
    admitted(device, pin, write=bool(pin["ports"]))
    if refresh.observed(device, pin["serial"]) > 900:
        raise ValueError(f"{device.name}: stale baseline MAC collection")


def execute(policy, inventory, library, wave, approval=None):
    if policy["mode"] != "live":
        raise ValueError("rehearsal inventory cannot be executed")
    pins = policy["switches"]
    names = sorted(name for name, pin in pins.items() if pin["wave"] == wave)
    if not names or len(names) > 10:
        raise ValueError("wave must have 1..10 members")
    # Verify canaries and the previous wave, not all earlier waves on every site run.
    dependencies = {link["far"][0] for link in policy["bridges"] if link["near"][0] in names}
    for name, pin in pins.items():
        if name in dependencies or (wave and pin["wave"] in {0, wave - 1} and pin["ports"]):
            device = inventory[name]
            _health(device, pin)
            with collectors.connect(device) as session:
                facts, config = collectors.read_switch(session, device, bool(pin["ports"]))
                check_identity(device, pin, facts, library)
                if commands(device, pin, config, policy):
                    raise ValueError(f"{name}: earlier wave not converged")
    plans = []
    for name in names:
        device = inventory[name]
        pin = pins[name]
        _health(device, pin)
        with collectors.connect(device) as session:
            facts, config = collectors.read_switch(session, device, bool(pin["ports"]))
            check_identity(device, pin, facts, library)
            plans.append(
                {
                    "device": asdict(device),
                    "commands": commands(device, pin, config, policy),
                    "before": sha256(config).hexdigest() if config else None,
                }
            )
    document = {"policy": policy, "wave": wave, "targets": plans}
    if not approval:
        return {"plan": document, "sha256": change.digest(document)}
    change.authorize(document, approval)
    from . import backup

    completed = {}
    for item in plans:
        name = item["device"]["name"]
        if not item["commands"]:
            continue
        device = inventory[name]
        pin = pins[name]
        _health(device, pin)
        with collectors.connect(device) as session:
            facts, config = collectors.read_switch(session, device, True)
            check_identity(device, pin, facts, library)
            if sha256(config).hexdigest() != item["before"]:
                raise ValueError("configuration drift before backup")
            revision = backup.save(device, config)
            facts, current = collectors.read_switch(session, device, True)
            check_identity(device, pin, facts, library)
            if config != current:
                raise ValueError("configuration drift during backup")
            session.send_config_set(
                item["commands"],
                error_pattern=r"(?im)^\s*(?:%|error:|invalid input|permission denied|incomplete command|ambiguous command)",
            )
            facts, after = collectors.read_switch(session, device, True)
            check_identity(device, pin, facts, library)
            if commands(device, pin, after, policy):
                raise RuntimeError(f"{name}: verification failed; stop and review backup {revision}")
            completed[name] = revision
        for link in policy["bridges"]:
            if link["near"][0] == name:
                far = link["far"][0]
                with collectors.connect(inventory[far]) as session:
                    facts, _ = collectors.read_switch(session, inventory[far], False)
                    check_identity(inventory[far], pins[far], facts, library)
    return {
        "status": "verified running config" if completed else "already converged",
        "backups": completed,
    }
