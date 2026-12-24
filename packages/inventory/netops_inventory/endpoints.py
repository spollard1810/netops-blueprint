"""Where each MAC address is plugged in: the rules, without NetBox or a database (tests/test_endpoints.py).

  locate    many sightings of a MAC become its one edge port
  compare   what changed since the last run, so an unchanged network writes nothing

A sighting is one record in our terms (FIELDS): a MAC currently in that switch's MAC table.
"""

import re
from collections import Counter

FIELDS = ("mac", "switch", "port", "vlan", "seen", "ip", "hostname")
# What another system knows about a MAC address, wherever it is plugged in (NetBox fills these in, sync.identify).
IDENTITY = ("mac", "category", "maker", "product", "hostname", "access")
CAMERA = "Camera"  # the one category with a meaning here; a connector's mapping decides who gets it
ACTIVE = "active"
MISSING = "missing"


def normalize(value):
    """aa:bb:cc:dd:ee:ff from colon, dash, Cisco dotted or bare notation; None if it is not one whole MAC."""
    compact = re.sub(r"[:.\-\s]", "", str(value)).lower()
    if not re.fullmatch(r"[0-9a-f]{12}", compact):
        return None
    return ":".join(compact[i : i + 2] for i in range(0, 12, 2))


def formats(mac):
    """Every notation people paste, as one searchable text."""
    bare = mac.replace(":", "")
    dotted = ".".join(bare[i : i + 4] for i in range(0, 12, 4))
    return f"{mac} {mac.replace(':', '-')} {dotted} {bare}"


def locate(sightings, uplinks, own):
    """{mac: sighting} with one edge port per MAC.

    `uplinks` are (switch, port) pairs towards other network devices: every switch on the path sees the MAC there.
    `own` are MACs of the network devices themselves. A MAC seen only on uplinks is left out: it is behind a switch
    nobody polls, and naming the uplink would send someone to the wrong place.
    """
    edge = [s for s in sightings if (s["switch"], s["port"]) not in uplinks and s["mac"] not in own]
    crowd = Counter((s["switch"], s["port"]) for s in edge)
    best = {}
    for sighting in edge:
        # Newest wins. On a tie the emptier port does: an undeclared uplink carries many MACs, a desk port few.
        rank = (
            sighting["seen"],
            -crowd[sighting["switch"], sighting["port"]],
            sighting["switch"],
            sighting["port"],
        )
        current = best.get(sighting["mac"])
        if current is None or rank > current[0]:
            best[sighting["mac"]] = (rank, sighting)
    return {mac: sighting for mac, (_, sighting) in best.items()}


def compare(known, located, polled):
    """{"new", "moved", "changed", "missing"}: MACs per kind of change.

    `known` is {mac: {"switch", "port", "status", ...}} as stored. `polled` are the switches whose MAC table was read
    successfully just now: a MAC is missing only if its own switch answered and no longer has it. A sighting without an
    address or name is no change: the last known one is kept.
    """
    result = {"new": [], "moved": [], "changed": [], "missing": []}
    for mac, sighting in located.items():
        before = known.get(mac)
        if before is None:
            result["new"].append(mac)
        elif (before["switch"], before["port"]) != (sighting["switch"], sighting["port"]):
            result["moved"].append(mac)
        elif (
            before["status"] != ACTIVE
            or before.get("vlan") != sighting.get("vlan")
            or any(sighting.get(key) and before.get(key) != sighting[key] for key in ("ip", "hostname"))
        ):
            result["changed"].append(mac)
    for mac, before in known.items():
        if mac not in located and before["status"] == ACTIVE and before["switch"] in polled:
            result["missing"].append(mac)
    return result
