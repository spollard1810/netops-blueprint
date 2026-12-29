"""Incremental MAC notifications on already managed brownfield switches only."""

import re
from collections import Counter
from ipaddress import ip_address, ip_interface

from netops_inventory.model import Facts, identifier, label, load

from . import Refused, change, intent, refresh, sections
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
        if device.platform not in change.NETWORK_OS or device.role not in {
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
        raise Refused("review the existing SNMPv3 notification destination")
    # Enabling a global switch can activate other ports or send to other receivers.
    if any(line.startswith("snmp-server host ") and line != expected for line in lines):
        raise Refused("review additional notification destinations")
    global_lines, port_lines = PROFILES[device.platform]
    operations = [line for line in global_lines if line not in lines]
    if operations:
        for head, *inside in sections.blocks(text):
            if head.removeprefix("interface ") not in pin["ports"] and any(
                line.strip().startswith(("snmp trap mac-notification change", "mac-notify traps"))
                for line in inside
            ):
                raise Refused("global activation would affect unapproved ports")
    for port in pin["ports"]:
        blocks = [block for block in sections.blocks(text) if block[0] == f"interface {port}"]
        if len(blocks) != 1:
            raise ValueError("expected one physical interface block")
        block = {line.strip() for line in blocks[0][1:]}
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
            raise Refused("target must be explicit standalone L2 access")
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
        raise Refused(f"{device.name}: identity or software changed")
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
        raise Refused(f"{device.name}: NetBox identity or eligibility mismatch")


def _health(device, pin):
    admitted(device, pin, write=bool(pin["ports"]))
    if refresh.observed(device, pin["serial"]) > 900:
        raise Refused(f"{device.name}: stale baseline MAC collection")


def _about(config, ports):
    """What the change depends on. The rest of the switch is not in the digest: an older Catalyst keeps changing a line itself."""
    heads = {f"interface {port}" for port in ports}
    found = [
        "\n".join(block)
        for block in sections.blocks(config)
        if block[0] in heads or block[0].startswith(("snmp-server ", "mac address-table notification "))
    ]
    return "\n".join(found)


def changes(operations):
    """The rendered operations as every push has them: the global lines, then those of each port."""
    result = [{"parents": [], "lines": []}]
    for operation in operations:
        if operation.startswith("interface "):
            result.append({"parents": [operation], "lines": []})
        elif operation != "exit":
            result[-1]["lines"].append(operation)
    return [change for change in result if change["lines"]]


def dependencies(policy, name):
    """Far bridge sides must stay verified; canaries and the previous wave must already be converged."""
    pins = policy["switches"]
    wave = pins[name]["wave"]
    far = {link["far"][0] for link in policy["bridges"] if link["near"][0] == name}
    earlier = {
        other
        for other, pin in pins.items()
        if other != name and wave and pin["wave"] in {0, wave - 1} and pin["ports"]
    }
    return sorted(earlier | far)


def target(policy, inventory, name):
    """One device plus the peers whose state gates it, with the read-only commands for each."""
    if policy["mode"] != "live":
        raise Refused("rehearsal inventory cannot be executed")
    if name not in policy["switches"]:
        raise ValueError("device not in the approved wave plan")
    pins = policy["switches"]
    return {
        "ticket": policy["ticket"],
        "target": change.target(inventory[name]),
        "peers": [
            change.target(inventory[peer], config=bool(pins[peer]["ports"]))
            for peer in dependencies(policy, name)
        ],
    }


def execute(policy, inventory, library, name, raw, approval=None, *, verify=False, ticket=None):
    """Gate one device of an approved wave like every push (netops.intent.gate). `ticket`: the one the person entered."""
    found = target(policy, inventory, name)
    if ticket and ticket != policy["ticket"]:
        raise Refused(f"the site policy is for {policy['ticket']}, not {ticket}")
    if raw is None:
        return found
    pins = policy["switches"]
    for peer in [] if verify else dependencies(policy, name):  # afterwards only this switch matters
        device, pin = inventory[peer], pins[peer]
        facts, config = change.observed(device, raw[peer], config=bool(pin["ports"]))
        check_identity(device, pin, facts, library)
        _health(device, pin)
        if missing := commands(device, pin, config, policy):
            ports = [line.split()[1] for line in missing if line.startswith("interface ")]
            raise Refused(
                f"{peer}: earlier wave not converged, lines are missing on {', '.join(ports) or 'the switch'}. If somebody "
                "took them off a port on purpose, take that port out of inventory/sites/ by review"
            )
    device, pin = inventory[name], pins[name]
    if not verify:
        _health(device, pin)

    def work(facts, config):
        check_identity(device, pin, facts, library)
        lines = changes(commands(device, pin, config.encode(), policy))
        if lines:
            sections.refuse_without_undo(device.platform, config)
        return {
            "blocks": ["mac-notification"],
            "running": _about(config, pin["ports"]),
            "intended": sections.render(lines),
            "changes": lines,
            "rollback": [
                item | {"lines": [f"no {line}" for line in reversed(item["lines"])]}
                for item in reversed(lines)
            ],
            "reviewed": {"policy": policy, "wave": pin["wave"]},
        }

    return intent.gate(device, raw[name], approval, work, verify=verify)
