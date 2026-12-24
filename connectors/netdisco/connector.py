"""Netdisco: which MAC is on which port right now. Reads its database with the read-only login in NETDISCO_DSN.

Netdisco polls the switches; this never contacts one.
"""

import os
from pathlib import Path

from netops_inventory import descriptions, endpoints, mapping
from netops_inventory.bridges import infer
from netops_inventory.endpoints import FIELDS

# A MAC is current when the switch's latest MAC table read still had it, or when it only went quiet: switches forget a
# silent device after minutes, but its link stays up. The address and names are the newest ones. `active` counts only for
# the quiet ones: Netdisco clears it on the right port as soon as another switch sees the MAC through its uplink.
SIGHTINGS = """
SELECT n.mac::text AS "node.mac", host(n.switch) AS "node.switch", n.port AS "node.port", n.vlan AS "node.vlan",
       n.time_last AT TIME ZONE %(zone)s AS "node.time_last",
       host(a.ip) AS "node_ip.ip", a.dns AS "node_ip.dns", b.nbname AS "node_nbt.nbname"
FROM node n
JOIN device d ON d.ip = n.switch
LEFT JOIN device_port p ON p.ip = n.switch AND p.port = n.port
LEFT JOIN LATERAL (
    SELECT ip, dns FROM node_ip WHERE mac = n.mac AND active ORDER BY time_last DESC, ip LIMIT 1) a ON true
LEFT JOIN LATERAL (
    SELECT nbname FROM node_nbt WHERE mac = n.mac AND active ORDER BY time_last DESC LIMIT 1) b ON true
WHERE n.time_last >= d.last_macsuck
    OR (n.active AND p.up = 'up' AND n.time_last AT TIME ZONE %(zone)s >= now() - make_interval(secs => %(quiet)s))
"""
# Ports with a neighbor, and the port-channel they belong to. Netdisco's own `is_uplink` also marks ports of phones,
# cameras and access points (they announce themselves like switches do) and every port-channel. A port is an uplink here
# when the neighbor is a device Netdisco reads, or an unknown one that is no phone or access point and has many MACs.
# An access point may be a wireless bridge to another switch, whose devices then show up on its port as well. So its port is
# never an uplink (its Wi-Fi clients are found there), but any other port is a better answer.
NEIGHBORS = """
WITH load AS (
    SELECT n.switch, n.port, count(DISTINCT n.mac) AS macs FROM node n JOIN device d ON d.ip = n.switch
    WHERE n.time_last >= d.last_macsuck GROUP BY n.switch, n.port),
neighbor AS (
    SELECT p.ip, p.port, p.slave_of,
           p.remote_ip IN (SELECT ip FROM device UNION SELECT alias FROM device_ip) AS known,
           coalesce(q.remote_is_phone, false) AS phone, coalesce(q.remote_is_wap, false) AS wap,
           coalesce(l.macs, 0) > %(crowd)s AS crowd
    FROM device_port p
    LEFT JOIN device_port_properties q ON q.ip = p.ip AND q.port = p.port
    LEFT JOIN load l ON l.switch = p.ip AND l.port = coalesce(p.slave_of, p.port)
    WHERE p.is_uplink AND p.remote_ip IS NOT NULL)
SELECT DISTINCT host(ip) AS switch, unnest(ARRAY[port, slave_of]) AS port,
       NOT wap AND (coalesce(known, false) OR crowd) AS uplink
FROM neighbor WHERE wap OR NOT phone
"""
OWN = "SELECT DISTINCT mac::text AS mac, host(ip) AS switch FROM device_port WHERE mac IS NOT NULL"
SWITCHES = """
SELECT host(ip) AS address, name, last_macsuck AT TIME ZONE %(zone)s >= now() - make_interval(secs => %(age)s) AS fresh
FROM device
"""


# What the devices say about themselves and their neighbors, for the comparison with NetBox.
DISCOVERED = """
SELECT host(d.ip) AS address, d.name, d.serial,
       (SELECT array_agg(p.port) FROM device_port p WHERE p.ip = d.ip AND p.up = 'up' AND p.type = 'ethernetCsmacd') AS up
FROM device d
"""
LINKS = """
SELECT host(p.ip) AS address, p.port, host(p.remote_ip) AS remote, p.remote_port, p.remote_id AS remote_name
FROM device_port p LEFT JOIN device_port_properties q ON q.ip = p.ip AND q.port = p.port
WHERE p.remote_ip IS NOT NULL AND p.up = 'up' AND NOT coalesce(q.remote_is_phone, false) AND NOT coalesce(q.remote_is_wap, false)
"""
ACCESS_POINTS = """
SELECT host(p.ip) AS switch, p.port, coalesce(p.remote_id, host(p.remote_ip)) AS name
FROM device_port p JOIN device_port_properties q ON q.ip = p.ip AND q.port = p.port
WHERE q.remote_is_wap AND p.up = 'up' AND p.remote_ip IS NOT NULL
"""
ALIASES = "SELECT host(alias) AS alias, host(ip) AS address FROM device_ip"
POWER = """
SELECT p.status FROM device_port_power p JOIN (SELECT ip, ip AS address FROM device UNION SELECT ip, alias FROM device_ip) n
    ON n.ip = p.ip
WHERE n.address = %(address)s::inet AND p.port = %(port)s
"""


# The ports a switch has, by every address it is known under. No subinterfaces, VLANs, tunnels or stacking ports.
PORTS = """
SELECT host(n.address) AS address, array_agg(p.port ORDER BY p.port) AS ports
FROM device_port p
JOIN (SELECT ip, ip AS address FROM device UNION SELECT ip, alias FROM device_ip) n ON n.ip = p.ip
WHERE (p.type = 'ethernetCsmacd' AND p.port !~ '[.:]') OR p.port ~* '^port-channel[0-9]+$'
GROUP BY n.address
"""


def ports():
    return {row["address"]: row["ports"] for row in _query(PORTS)}


def uplinks(address):
    """(ports of the switch at `address` that lead to other switches, whether Netdisco read it lately)"""
    around = topology()
    known = {row["alias"]: row["address"] for row in _query(ALIASES)}.get(address, address)
    info = around["switches"].get(known)
    return {port for switch, port in around["uplinks"] if switch == known}, bool(info and info["fresh"])


def gives_power(address, port):
    """Whether the port powers a device at the moment."""
    return any(row["status"] == "deliveringPower" for row in _query(POWER, address=address, port=port))


def neighbors():
    """[(switch, port, mark, address of the neighbor or None, its name, its port)]: access points, and switches Netdisco reads."""
    known = {row["alias"]: row["address"] for row in _query(ALIASES)}
    known |= {row["address"]: row["address"] for row in _query(SWITCHES)}
    found = [
        (row["switch"], row["port"], descriptions.POINT, None, row["name"], "")
        for row in _query(ACCESS_POINTS)
    ]
    for row in _query(LINKS):
        if remote := known.get(row["remote"]):
            name, port = row["remote_name"], row["remote_port"]
            found.append((row["address"], row["port"], descriptions.SWITCH, remote, name, port))
    return found


def discovered():
    return {
        "devices": _query(DISCOVERED),
        "links": _query(LINKS),
        "aliases": {row["alias"]: row["address"] for row in _query(ALIASES)},
    }


def bridges():
    """Wireless links between switches (netops_inventory.bridges), with the names of the two access points."""
    fields, around = load_mapping(), topology()
    names = {(row["switch"], row["port"]): row["name"] for row in _query(ACCESS_POINTS)}
    rows = records(read(fields)[0], fields)
    own = {row["mac"]: row["switch"] for row in _query(OWN)}
    located = endpoints.locate(rows, around["uplinks"], set(own), around["doubtful"])
    return [
        link | {"names": tuple(names[end] for end in link["ends"])}
        for link in infer(rows, names, own, located)
    ]


def load_mapping(overrides=None):
    fields = mapping.read(Path(__file__).with_name("mapping.yml"), "netdisco", overrides)
    return fields.require("mac", "switch", "port", "seen")


def _query(sql, **more):
    import psycopg
    from psycopg.rows import dict_row

    parameters = {
        "zone": os.getenv("NETDISCO_TIMEZONE", "UTC"),
        # A switch not read for this long is unreachable: nothing on it may be called missing.
        "age": int(os.getenv("NETDISCO_MAX_AGE", "2400")),
        "quiet": int(os.getenv("NETDISCO_QUIET_AGE", "86400")),
        "crowd": int(os.getenv("NETDISCO_UPLINK_MACS", "5")),
    } | more
    with psycopg.connect(
        os.environ["NETDISCO_DSN"],
        connect_timeout=5,
        row_factory=dict_row,
        options="-c default_transaction_read_only=on -c statement_timeout=60000",
    ) as connection:
        return connection.execute(sql, parameters if "%(" in sql else None).fetchall()


def read(fields):
    """(rows, []): Netdisco's schema is fixed, so nothing can be absent."""
    return _query(SIGHTINGS), []


def records(rows, fields):
    """The rows in our terms (netops_inventory.endpoints.FIELDS); `seen` stays a time."""
    result = []
    for row in rows:
        record = {name: fields.get(name, row) for name in FIELDS}
        vlan = record["vlan"] or ""
        result.append(
            record
            | {
                "seen": fields.raw("seen", row),
                "vlan": int(vlan) if vlan.strip("0").isdigit() else None,
            }
        )
    return result


def topology():
    """What else the location rules need: uplinks, ports that may be one, the switches' own MACs, and each switch's name
    and freshness."""
    neighbors = [row for row in _query(NEIGHBORS) if row["port"]]
    uplinks = {(row["switch"], row["port"]) for row in neighbors if row["uplink"]}
    return {
        "uplinks": uplinks,
        "doubtful": {(row["switch"], row["port"]) for row in neighbors} - uplinks,
        "own": {row["mac"] for row in _query(OWN)},
        "switches": {
            row["address"]: {"name": row["name"], "fresh": bool(row["fresh"])}
            for row in _query(SWITCHES)
        },
    }
