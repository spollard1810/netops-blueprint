"""Where each MAC address is plugged in: the rules, without NetBox or a database (tests/test_endpoints.py).

  locate    many sightings of a MAC become its one edge port, and say when other ports claim it just as well
  hold      a MAC claimed by several ports does not jump between them
  compare   what changed since the last run, so an unchanged network writes nothing
  evidence  what backs a location: the source's time, why it is that sure, and which values are only the last known

A sighting is one record in our terms (FIELDS): a MAC currently in that switch's MAC table.
"""

import re
from collections import Counter
from datetime import datetime, timedelta

FIELDS = ("mac", "switch", "port", "vlan", "seen", "ip", "hostname")
# What another system knows about a MAC address, wherever it is plugged in (NetBox fills these in, sync.identify).
IDENTITY = ("mac", "category", "maker", "product", "access")
CAMERA = "Camera"  # the one category with a meaning here; a connector's mapping decides who gets it
ACTIVE = "active"
INFERRED = "inferred"  # a retained, shared or indirect sighting, not a direct attachment
MISSING = "missing"
STALE = "stale"  # its switch does not answer, so nobody knows
CONFLICT = "conflict"  # several ports have it at the same time, so the one shown is not certain
# Netdisco reads every switch within this long, so sightings this close together are not one before the other.
SIMULTANEOUS = timedelta(minutes=15)
CROWD = 5  # a port with more MACs than this probably leads to another switch (NETDISCO_UPLINK_MACS)

# The basis of a status, stored next to it so that nobody has to guess how sure it is.
DIRECT = "learned by its switch on this port only"
QUIET = "quiet: not in the last MAC table read, kept because the link stayed up"
NEIGHBOR = "the port has a neighbor that may be a switch or access point"
SHARED = "the port has other MAC addresses too"
SEVERAL_VLANS = "its port has it in several VLANs"
GONE = "its switch was read and no longer has it"
UNREAD = "its switch was not read on time"
PARTIAL = "most endpoints of its switch are absent from the MAC table just read"
UNREADABLE = "the source could not be read for too long"
UNCONFIGURED = "the source is not configured"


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


def locate(sightings, uplinks, own, doubtful=frozenset()):
    """{mac: sighting} with one edge port per MAC.

    `uplinks` are (switch, port) pairs towards other network devices: every switch on the path sees the MAC there.
    `own` are MACs of the network devices themselves. A MAC seen only on uplinks is left out: it is behind a switch
    nobody polls, and naming the uplink would send someone to the wrong place. `doubtful` ports have a neighbor that may
    be a camera or a small switch: any other port wins.

    When other ports have an equal claim at the same time, the sighting also gets "places": {(switch, port): vlan} of
    all of them, and "seen_at" with the time each one had it. A doubtful port is no claim against a normal one, nor a
    crowded port against a quiet one. "why" lists what makes a location "inferred".
    """
    edge = [s for s in sightings if (s["switch"], s["port"]) not in uplinks and s["mac"] not in own]
    crowd = Counter((s["switch"], s["port"]) for s in edge)
    best = {}
    for sighting in edge:
        # After that the newest wins. On a tie the emptier port does: an undeclared uplink carries many MACs, a desk port few.
        rank = (
            (sighting["switch"], sighting["port"]) not in doubtful,
            sighting["seen"],
            -crowd[sighting["switch"], sighting["port"]],
            sighting["switch"],
            sighting["port"],
        )
        current = best.get(sighting["mac"])
        if current is None or rank > current[0]:
            best[sighting["mac"]] = (rank, sighting)
    located = {}
    for mac, (_, sighting) in best.items():
        place = sighting["switch"], sighting["port"]
        reasons = (
            (QUIET, sighting.get("inferred")),
            (NEIGHBOR, place in doubtful),
            (SHARED, crowd[place] > 1),
        )
        if why := [reason for reason, applies in reasons if applies]:
            sighting = sighting | {"inferred": True, "why": why}
        located[mac] = sighting
    rivals, times = {}, {}
    for sighting in edge:
        winner = located[sighting["mac"]]
        place, first = (sighting["switch"], sighting["port"]), (winner["switch"], winner["port"])
        if (
            (place != first or sighting.get("vlan") != winner.get("vlan"))
            and (place in doubtful) == (first in doubtful)
            and (crowd[place] <= CROWD or crowd[first] > CROWD)
            and _together(winner["seen"], sighting["seen"])
        ):
            places = rivals.setdefault(sighting["mac"], {first: winner.get("vlan")})
            seen = times.setdefault(sighting["mac"], {first: winner["seen"]})
            seen[place] = max(seen.get(place, sighting["seen"]), sighting["seen"])
            # No arbitrary VLAN when the same port claims several for this MAC.
            places[place] = (
                None
                if place in places and places[place] != sighting.get("vlan")
                else sighting.get("vlan")
            )
    for mac, places in rivals.items():
        winner = located[mac]
        vlan = places[winner["switch"], winner["port"]]
        located[mac] = winner | {"places": places, "seen_at": times[mac], "vlan": vlan}
    return located


def moment(value):
    """A source's time: the database returns times, a sample answer text."""
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def _together(newer, older):
    return moment(newer) - moment(older) <= SIMULTANEOUS


def hold(known, located):
    """Keep a MAC that several ports claim on its stored port, if that is one of them: nothing shows it has moved."""
    for mac, sighting in located.items():
        before = known.get(mac)
        places = sighting.get("places")
        if before and places and (place := (before["switch"], before["port"])) in places:
            located[mac] = sighting | {
                "switch": place[0],
                "port": place[1],
                "vlan": places[place],
                "seen": sighting["seen_at"][place],
            }


def state(sighting, polled):
    """The status a located sighting stands for."""
    if sighting["switch"] not in polled:
        return STALE
    if "places" in sighting:
        return CONFLICT
    return INFERRED if sighting.get("inferred") else ACTIVE


def evidence(before, sighting, polled, held=()):
    """What backs a located sighting, as stored next to it: {"observed", "basis", "retained"}.

    `observed` is the source's own time for this port, never ours. `held` are switches whose reading is not believed yet.
    `retained` names the values stored `before` that this sighting lacks, so they are only the last known ones.
    """
    if sighting["switch"] in held:
        basis = PARTIAL
    elif sighting["switch"] not in polled:
        basis = UNREAD
    elif "places" in sighting:
        place = sighting["switch"], sighting["port"]
        others = sorted(
            f"{switch} {port}" for switch, port in sighting["places"] if (switch, port) != place
        )
        basis = f"also claimed by {', '.join(others)}" if others else SEVERAL_VLANS
    else:
        basis = "; ".join(sighting.get("why", [DIRECT]))
    retained = ",".join(
        name for name in ("ip", "hostname") if before and before.get(name) and not sighting.get(name)
    )
    return {"observed": moment(sighting.get("seen")), "basis": basis[:255], "retained": retained}


def compare(known, located, polled):
    """{"new", "moved", "changed", "missing", "stale"}: MACs per kind of change.

    `known` is {mac: {"switch", "port", "status", ...}} as stored. `polled` are the switches whose MAC table was read
    successfully just now: a MAC is missing only if its own switch answered and no longer has it. A sighting without an
    address or name is no change: the last known one is kept.
    """
    result = {"new": [], "moved": [], "changed": [], "missing": [], "stale": []}
    for mac, sighting in located.items():
        before = known.get(mac)
        if before is None:
            result["new"].append(mac)
        elif (before["switch"], before["port"]) != (sighting["switch"], sighting["port"]):
            result["moved"].append(mac)
        elif (
            before["status"] != state(sighting, polled)
            or before.get("vlan") != sighting.get("vlan")
            or any(sighting.get(key) and before.get(key) != sighting[key] for key in ("ip", "hostname"))
        ):
            result["changed"].append(mac)
    for mac, before in known.items():
        if mac in located or before["status"] == MISSING:
            continue
        if before["switch"] in polled:
            result["missing"].append(mac)
        elif before["status"] != STALE:
            result["stale"].append(mac)
    return result
