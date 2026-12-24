"""Where NetBox and the network disagree, from what Netdisco read last (script "Compare with the network").

Reports; the only thing it can create is a cable two devices themselves describe (LLDP or CDP), and only when a person
asks for it. Nothing is changed or removed: which side is right is a person's decision.
"""

import re
from collections import defaultdict
from importlib import import_module

from dcim.models import Cable, Device, Interface

SHOWN = 12  # ports named per line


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
    at = {}
    for device in devices:
        ip = device.primary_ip4 or device.primary_ip6
        if ip:
            at[str(ip.address.ip)] = device
    for alias, address in found["aliases"].items():
        if address in at:
            at.setdefault(alias, at[address])
    ports = defaultdict(lambda: defaultdict(list))
    rows = Interface.objects.filter(device__in=devices).select_related("device", "cable")
    for interface in rows:
        ports[interface.device_id][_key(interface.name)].append(interface)

    def port(device, name):
        same = ports[device.pk][_key(name)]
        exact = [i for i in same if i.name == name]
        return exact[0] if exact else same[0] if len(same) == 1 else None

    read = {row["address"]: row for row in found["devices"]}
    for address, device in at.items():
        if address in found["aliases"] and found["aliases"][address] != address:
            continue
        if address not in read:
            notes[device].append("Netdisco has never read it")
            continue
        serial = (read[address]["serial"] or "").strip()
        if serial and serial != device.serial:
            notes[device].append(
                f"serial number: NetBox {device.serial or '(none)'}, the device says {serial}"
            )
        up = [name for name in read[address]["up"] or [] if port(device, name) is None]
        if up:
            notes[device].append(f"ports in use that NetBox lacks: {_named(up)}")
    seen = {}
    for row in found["links"]:
        here, there = at.get(row["address"]), at.get(row["remote"])
        if here is None:
            continue
        if there is None:
            notes[here].append(
                f"{row['port']} leads to {row['remote_name'] or row['remote']}, which is not in NetBox"
            )
            continue
        a, b = port(here, row["port"]), port(there, row["remote_port"] or "")
        if a and b and a.device_id != b.device_id:
            seen[a.pk], seen[b.pk] = (a, b), (b, a)
    done = set()
    for a, b in seen.values():
        pair = frozenset((a.pk, b.pk))
        if pair in done:
            continue
        done.add(pair)
        if seen[a.pk][1].pk != b.pk or seen[b.pk][1].pk != a.pk:
            notes[a.device].append(
                f"{a.name} and its neighbor name different ports; nothing is suggested"
            )
        elif not a.cable_id and not b.cable_id:
            cables.append((a, b))
        else:
            for end, other in ((a, b), (b, a)):
                peers = list(end.connected_endpoints) if end.cable_id else []
                if end.cable_id and other not in peers:
                    documented = (
                        ", ".join(f"{getattr(p, 'device', '')} {p}".strip() for p in peers) or "nothing"
                    )
                    notes[end.device].append(
                        f"{end.name}: the documented cable leads to {documented}, the device says {other.device} {other.name}"
                    )
                elif not end.cable_id and other.cable_id:
                    notes[end.device].append(
                        f"{end.name}: no cable is documented, the device says {other.device} {other.name}"
                    )
    for address, row in read.items():
        if address not in at:
            notes[None].append(
                f"{row['name'] or address} ({address}) is read by Netdisco but is not in NetBox"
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
        text = f"{one or a} {a_port} - {link['names'][0]} ~ {link['names'][1]} - {b_port} {two or b}"
        if not link["sure"]:
            text += " (perhaps through another access point or switch: check on site)"
        out.append((one or two, text))
    return out


def connect(cables):
    for a, b in cables:
        cable = Cable(a_terminations=[a], b_terminations=[b], status="connected")
        cable.full_clean()
        cable.save()
