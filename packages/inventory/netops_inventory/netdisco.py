"""Where a camera is, by the rules of NetOps > Endpoints (endpoints.locate). Rules only: `reader` is the connector that reads
Netdisco's database (connectors/netdisco), and `sample` is a made-up answer to use instead.
"""

import os
import re
from datetime import UTC, datetime

from . import endpoints


def mac(value):
    if not re.fullmatch(
        r"[0-9a-f]{12}|[0-9a-f]{2}([:-])[0-9a-f]{2}(?:\1[0-9a-f]{2}){4}|[0-9a-f]{4}(?:\.[0-9a-f]{4}){2}",
        value,
        re.I,
    ):
        raise ValueError("expected one complete MAC address")
    compact = re.sub("[-:.]", "", value.lower())
    return ":".join(compact[i : i + 2] for i in range(0, 12, 2))


def resolve_addresses(addresses, sample=None, reader=None):
    """Return all recent active bindings for exact IPs, including conflicts across VRFs."""
    if not addresses:
        return {}
    result = {}
    for row in reader.bindings(addresses) if sample is None else sample.get("bindings", []):
        if row["ip"] in addresses:
            result.setdefault(row["ip"], set()).add(mac(row["mac"]))
    return result


def _dated(row):
    seen = endpoints.moment(row["seen"])
    if seen.utcoffset() is None:
        raise ValueError("Netdisco observation needs an explicit time zone")
    return {**row, "seen": seen.astimezone(UTC)}


def sightings(cameras, devices, sample=None, reader=None):
    """{MAC: (where it is or was last, or None; what a person should know about that)}.

    `cameras`: {MAC: the IP address its recorder has for it, or None}. `devices`: the switches and controllers that count.
    """
    switches = {device.address: device for device in devices if device.address}
    if not cameras:
        return {}
    if sample is not None:
        rows = [{"vlan": None, **row, "mac": mac(row["mac"])} for row in sample["nodes"]]
        current = [row for row in rows if row["active"]]
        around = {"uplinks": set(), "doubtful": set(), "announced": {}, "own": set()}
    else:
        fields = reader.load_mapping()
        current = reader.records(reader.read(fields)[0], fields)
        around = reader.topology()
    uplinks = around["uplinks"] | {(d.address, port) for d in devices for port in d.transit_ports}
    # Cameras announce themselves like switches do. A neighbor that is one of these cameras is no reason for doubt.
    known = {*cameras, *cameras.values()}
    doubtful = {
        place for place in around["doubtful"] if not around["announced"].get(place, set()) & known
    }
    places = endpoints.locate(
        [_dated(row) for row in current if row["switch"] in switches], uplinks, around["own"], doubtful
    )
    lost = cameras.keys() - places.keys()
    if sample is None:
        rows = reader.earlier(lost, fields) if lost else []
    last = {}
    # On no port now: the newest port it was on. One to another switch says only that it was somewhere behind that.
    for row in sorted(
        (_dated(row) for row in rows if row["mac"] in lost and row["switch"] in switches),
        key=lambda row: ((row["switch"], row["port"]) not in uplinks, row["seen"]),
    ):
        last[row["mac"]] = row
    found = {}
    for key in cameras:
        row, issues = places.get(key) or last.get(key), []
        device = row and switches[row["switch"]]
        wireless = device and device.platform in {"aruba-wlc", "aruba-ap"}
        if row and not wireless and (row["switch"], row["port"]) in uplinks:
            row, issues = None, ["transit observation only"]
        if row:
            age = (datetime.now(UTC) - row["seen"]).total_seconds()
            row = {
                "switch": row["switch"],
                "port": row["port"],
                "vlan": row["vlan"],
                "device": device.name,
                "site": device.site,
                "seen": row["seen"].isoformat(),
                "active": key in places,
                "stale": not 0 <= age <= int(os.getenv("NETDISCO_MAX_AGE", "2400")),
            }
        if wireless:
            row["attachment"] = "wireless"
            issues.append("wireless association, not a switch port")
        if not row or not row["active"] or row["stale"]:
            issues.append("no recent MAC observation")
        elif "places" in places[key]:
            issues.append("multiple active locations")
        elif not wireless:
            why = places[key].get("why", ())
            issues += [reason for reason in (endpoints.NEIGHBOR, endpoints.SHARED) if reason in why]
        found[key] = row, issues
    return found


def port_power(rows, devices, sample=None, reader=None):
    """Netdisco polls the switch over SNMP. Power belongs to a port, never to a MAC."""
    allowed = {d.address for d in devices if d.address}
    ports = {
        (r["last"]["switch"], r["last"]["port"])
        for r in rows
        if r["last"]
        and not r["last"].get("attachment")
        and r["last"]["switch"] in allowed
        and "multiple active locations" not in r["issues"]
    }
    if not ports:
        return {}
    readings = reader.power(ports) if sample is None else sample.get("port_power", [])
    return {(p["switch"], p["port"]): p for p in readings if (p["switch"], p["port"]) in ports}
