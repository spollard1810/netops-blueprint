"""Where NetBox and the network disagree, from what Netdisco read last (script "Compare with the network").

Reports; the only thing it can create is a cable both its devices describe (LLDP or CDP), and only when a person asks for
it. A report is an observation: one that is one-sided, old, or contradicted by another suggests nothing, and a cable made
from reports says so. Nothing is changed or removed: which side is right is a person's decision.
"""

import re
from collections import defaultdict
from hashlib import sha256
from importlib import import_module

from dcim.models import Cable, Device, Interface

SHOWN = 12  # ports named per line
ORIGIN = "From LLDP/CDP reports of both ends (Netdisco), added with Compare with the network; not checked on site"


def typed(text):
    """A text from the network for NetBox's logs and comments, which would show formatting, links and pictures in it."""
    return "`" + " ".join(str(text).replace("`", "'").split()) + "`"


def _key(port):
    """The same for `Gi1/0/1`, `GigabitEthernet1/0/1` and `GigabitEthernet 1/0/1`: neighbors use any of them."""
    found = re.fullmatch(r"([A-Za-z-]+)\s*(\d[\d/.:]*)", port.strip())
    return (found[1][:2].lower(), found[2]) if found else port.strip().lower()


def _named(ports):
    ports = sorted(ports)
    more = f" and {len(ports) - SHOWN} more" if len(ports) > SHOWN else ""
    return ", ".join(ports[:SHOWN]) + more


def compare(found, devices):
    """({device: [what differs]}, [suggested cables as (port, port)]). `found`: connector.discovered()."""
    notes, cables = defaultdict(list), []
    primary = defaultdict(list)
    for device in devices:
        ip = device.primary_ip4 or device.primary_ip6
        if ip:
            primary[str(ip.address.ip)].append(device)
    at = {}
    for address, same in primary.items():
        if len(same) == 1:
            at[address] = same[0]
            continue
        for device in same:
            notes[device].append(
                f"another device also has the address {address}: what Netdisco read there is not used"
            )
    for alias, address in found["aliases"].items():
        if address in at and alias not in primary:
            at[alias] = at[address]
    ports = defaultdict(lambda: defaultdict(list))
    known = {device.pk: device for device in devices}
    # Of every port of the network only what is needed here, and one object per device for all of its ports.
    rows = Interface.objects.filter(device__in=known).only("name", "_name", "device", "cable", "_path")
    for interface in rows.iterator():
        interface.device = known[interface.device_id]
        ports[interface.device_id][_key(interface.name)].append(interface)

    def port(device, name):
        same = ports[device.pk][_key(name)]
        exact = [i for i in same if i.name == name]
        return exact[0] if exact else same[0] if len(same) == 1 else None

    read = {row["address"]: row for row in found["devices"]}
    fresh = set()
    for address, device in at.items():
        if address in found["aliases"] and found["aliases"][address] != address:
            continue
        if address not in read:
            notes[device].append("Netdisco has never read it")
            continue
        if read[address].get("fresh"):
            fresh.add(device.pk)
        else:
            notes[device].append(
                "Netdisco has not read it lately: what it says may be out of date, and no cable is suggested"
            )
        serial = (read[address]["serial"] or "").strip()
        if serial and serial != device.serial:
            if device.serial:
                fresh.discard(device.pk)
            notes[device].append(
                f"serial number: NetBox {device.serial or '(none)'}, the device says {typed(serial)}"
            )
        up = [name for name in read[address]["up"] or [] if port(device, name) is None]
        if up:
            notes[device].append(f"ports in use that NetBox lacks: {_named(up)}")
    said = {}  # (port, port) by primary key: the first one's device reports the second on it
    # Per port, every port any report puts at its other end; None: one that NetBox cannot name.
    named = defaultdict(set)
    for row in found["links"]:
        here, there = at.get(row["address"]), at.get(row["remote"])
        a = port(here, row["port"]) if here else None
        b = port(there, row["remote_port"] or "") if there else None
        if a:
            named[a.pk].add(b.pk if b else None)
        if b:
            named[b.pk].add(a.pk if a else None)
        if here is None:
            continue
        if there is None:
            notes[here].append(
                f"{row['port']} leads to {typed(row['remote_name'] or row['remote'])}, which is not in NetBox"
            )
        elif a is None or b is None:
            named_port = typed(row["remote_port"]) if row["remote_port"] else "(no port named)"
            notes[here].append(
                f"{row['port']} leads to {there} {named_port}: "
                "NetBox cannot tell which ports these are; nothing is suggested"
            )
        elif a.device_id != b.device_id:
            said[a.pk, b.pk] = (a, b)
    done, disputed = set(), set()
    for a, b in said.values():
        pair = frozenset((a.pk, b.pk))
        if pair in done:
            continue
        done.add(pair)
        if named[a.pk] != {b.pk} or named[b.pk] != {a.pk}:
            for end in (a, b):
                if len(named[end.pk]) > 1 and end.pk not in disputed:
                    disputed.add(end.pk)
                    notes[end.device].append(
                        f"{end.name}: neighbor reports name different ports; nothing is suggested"
                    )
            continue
        mutual = (b.pk, a.pk) in said
        only = "" if mutual else f" (only {a.device} reports this link)"
        if not a.cable_id and not b.cable_id:
            if not mutual:
                notes[a.device].append(
                    f"{a.name}: only this end reports {b.device} {b.name}; nothing is suggested"
                )
            elif a.device_id in fresh and b.device_id in fresh:
                cables.append((a, b))
            continue
        for end, other in ((a, b), (b, a)):
            peers = list(end.connected_endpoints) if end.cable_id else []
            if end.cable_id and other not in peers:
                documented = ", ".join(f"{getattr(p, 'device', '')} {p}".strip() for p in peers)
                notes[end.device].append(
                    f"{end.name}: the documented cable leads to {documented or 'nothing'}, "
                    f"the device says {other.device} {other.name}{only}"
                )
            elif not end.cable_id and other.cable_id:
                notes[end.device].append(
                    f"{end.name}: no cable is documented, the device says {other.device} {other.name}{only}"
                )
    for address, row in read.items():
        if address not in at and address not in primary:
            notes[None].append(
                f"{typed(row['name'] or address)} ({address}) is read by Netdisco but is not in NetBox"
            )
    return notes, sorted(cables, key=lambda pair: (pair[0].device.name, pair[0]._name))


def run(device=None):
    found = import_module("connectors.netdisco.connector").discovered()
    devices = Device.objects.filter(status="active", platform__isnull=False).select_related(
        "primary_ip4", "primary_ip6"
    )
    notes, cables = compare(found, list(devices))
    if device is not None:
        notes = {device: notes.get(device, [])}
        cables = [pair for pair in cables if device.pk in (pair[0].device_id, pair[1].device_id)]
    return notes, cables


def wireless(device=None):
    """[(device, text)]: switches linked through the air by two access points (netops_inventory.bridges)."""
    at = {}
    for item in Device.objects.filter(status="active", primary_ip4__isnull=False).select_related(
        "primary_ip4"
    ):
        at[str(item.primary_ip4.address.ip)] = item
    out = []
    for link in import_module("connectors.netdisco.connector").bridges():
        (a, a_port), (b, b_port) = link["ends"]
        one, two = at.get(a), at.get(b)
        if device is not None and device not in (one, two):
            continue
        far = " ~ ".join(typed(name) for name in link["names"])
        text = f"{one or a} {a_port} - {far} - {b_port} {two or b}"
        if not link["sure"]:
            text += " (perhaps through another access point or switch: check on site)"
        out.append((one or two, text))
    return out


def digest(cables):
    """The exact proposed interfaces and the names the operator saw, independent of poll order."""
    pairs = sorted(
        sorted((end.device_id, end.device.name, end.pk, end.name) for end in pair) for pair in cables
    )
    return sha256(repr(pairs).encode()).hexdigest()


def connect(cables):
    for a, b in cables:
        cable = Cable(a_terminations=[a], b_terminations=[b], status="connected", description=ORIGIN)
        cable.full_clean()
        cable.save()
