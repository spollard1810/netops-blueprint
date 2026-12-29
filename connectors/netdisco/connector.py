"""Netdisco: which MAC is on which port right now. Reads its database with the read-only login in NETDISCO_DSN.

Netdisco polls the switches; this never contacts one. Every other reader asks here: no other file knows its tables. Asking
Netdisco for a reading goes through its web API with another login (netops/refresh.py).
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
       (n.time_last >= d.last_macsuck AND n.time_last AT TIME ZONE %(zone)s <= now()) AS current_poll,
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
    SELECT p.ip, p.port, p.slave_of, p.remote_ip, p.remote_id,
           p.remote_ip IN (SELECT ip FROM device UNION SELECT alias FROM device_ip) AS known,
           coalesce(q.remote_is_phone, false) AS phone, coalesce(q.remote_is_wap, false) AS wap,
           coalesce(l.macs, 0) > %(crowd)s AS crowd
    FROM device_port p
    LEFT JOIN device_port_properties q ON q.ip = p.ip AND q.port = p.port
    LEFT JOIN load l ON l.switch = p.ip AND l.port = coalesce(p.slave_of, p.port)
    WHERE p.is_uplink AND p.remote_ip IS NOT NULL)
SELECT DISTINCT host(ip) AS switch, unnest(ARRAY[port, slave_of]) AS port,
       NOT wap AND (coalesce(known, false) OR crowd) AS uplink, host(remote_ip) AS address, remote_id AS name,
       ARRAY(SELECT mac::text FROM node_ip WHERE node_ip.ip = remote_ip AND active) AS macs
FROM neighbor WHERE wap OR NOT phone
"""
OWN = "SELECT DISTINCT mac::text AS mac, host(ip) AS switch FROM device_port WHERE mac IS NOT NULL"
SWITCHES = """
SELECT host(ip) AS address, name, last_macsuck AT TIME ZONE %(zone)s BETWEEN now() - make_interval(secs => %(age)s) AND now() AS fresh
FROM device
"""


# What the devices say about themselves and their neighbors, for the comparison with NetBox. Neighbors are read by the
# daily discover: `fresh` is a discover within 26 hours. None or one dated ahead of the clock is not.
DISCOVERED = """
SELECT host(d.ip) AS address, d.name, d.serial,
       coalesce(d.last_discover AT TIME ZONE %(zone)s BETWEEN now() - interval '26 hours' AND now(), false) AS fresh,
       (SELECT array_agg(p.port) FROM device_port p WHERE p.ip = d.ip AND p.up = 'up' AND p.type = 'ethernetCsmacd') AS up
FROM device d
"""
# When each device last answered over SNMP.
ANSWERED = """
WITH seen AS (SELECT ip, greatest(last_discover, last_macsuck) AT TIME ZONE %(zone)s AS answered FROM device)
SELECT host(ip) AS address, answered FROM seen
UNION ALL
SELECT host(alias), max(answered) FROM seen JOIN device_ip USING (ip)
WHERE alias NOT IN (SELECT ip FROM device) GROUP BY alias HAVING count(DISTINCT ip) = 1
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
LAST_READ = """
SELECT serial, extract(epoch FROM now() - last_macsuck AT TIME ZONE %(zone)s) AS age FROM device
WHERE ip = %(address)s::inet OR (NOT EXISTS (SELECT 1 FROM device WHERE ip = %(address)s::inet)
    AND ip IN (SELECT ip FROM device_ip WHERE alias = %(address)s::inet))
"""


# For cameras (netops_inventory/netdisco.py): the MAC behind an IP address, every sighting of a MAC that is on no port now,
# however old, and whether a port gives power.
BINDINGS = """
SELECT DISTINCT host(ip) AS ip, mac::text AS mac FROM node_ip WHERE ip = ANY(%(addresses)s::inet[]) AND active
    AND time_last AT TIME ZONE %(zone)s BETWEEN now() - make_interval(secs => %(age)s) AND now()
"""
EARLIER = """
SELECT mac::text AS "node.mac", host(switch) AS "node.switch", port AS "node.port", vlan AS "node.vlan",
       time_last AT TIME ZONE %(zone)s AS "node.time_last"
FROM node WHERE mac = ANY(%(macs)s::macaddr[]) AND time_last IS NOT NULL
"""
PORT_POWER = """
SELECT host(p.ip) AS switch, p.port, p.status, d.last_discover AT TIME ZONE %(zone)s AS discovery
FROM unnest(%(switches)s::inet[], %(ports)s::text[]) AS wanted(ip, port)
JOIN device_port_power p USING (ip, port) LEFT JOIN device d ON d.ip = p.ip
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


def addresses():
    """{address Netdisco reads a device under: every address it has}"""
    found = {row["address"]: {row["address"]} for row in _query(SWITCHES)}
    for row in _query(ALIASES):
        if row["address"] in found:
            found[row["address"]].add(row["alias"])
    return found


def last_read(address):
    """(serial number, seconds since its MAC table was read or None) of the one device with this address. The device
    Netdisco reads under it comes first: two switches of a pair can both have an address of the other among theirs."""
    rows = _query(LAST_READ, address=address)
    if len(rows) != 1:
        raise ValueError("Netdisco has no such device, or several")
    return rows[0]["serial"], None if rows[0]["age"] is None else int(rows[0]["age"])


def bindings(addresses):
    """[{ip, mac}] of these addresses in the latest ARP tables. One address can have several, in different VRFs."""
    return _query(BINDINGS, addresses=sorted(addresses))


def earlier(macs, fields):
    """Every sighting of these MACs Netdisco still has, in our terms like `records`."""
    return records(_query(EARLIER, macs=sorted(macs)), fields)


def power(ports):
    """[{switch, port, status, discovery}] of these (switch, port) pairs. Power belongs to a port, never to a MAC."""
    switches, names = zip(*sorted(ports), strict=True)
    return _query(PORT_POWER, switches=list(switches), ports=list(names))


def uplinks(address):
    """(ports of the switch at `address` that lead to other switches, whether Netdisco read it lately)"""
    around = topology()
    known = {row["alias"]: row["address"] for row in _query(ALIASES)}.get(address, address)
    info = around["switches"].get(known)
    return {port for switch, port in around["uplinks"] if switch == known}, bool(info and info["fresh"])


def seen_after(address, port, after):
    """Independent evidence of forwarding since a restart, not proof of service recovery."""
    return bool(
        _query(
            """
        SELECT 1 FROM node n JOIN device d ON n.switch = d.ip
        WHERE d.ip = %(address)s::inet AND n.port = %(port)s AND n.time_last >= d.last_macsuck
          AND d.last_macsuck AT TIME ZONE %(zone)s > %(after)s::timestamptz
          AND d.last_macsuck AT TIME ZONE %(zone)s BETWEEN now() - make_interval(secs => %(age)s) AND now()
          AND n.time_last AT TIME ZONE %(zone)s <= now()
        LIMIT 1
        """,
            address=address,
            port=port,
            after=after,
        )
    )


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


def answered():
    return _query(ANSWERED)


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
                "inferred": not row.get("current_poll", True),
                "vlan": int(vlan) if vlan.strip("0").isdigit() else None,
            }
        )
    return result


def topology():
    """What else the location rules need: uplinks, ports that may be one, who their neighbors are (IP and MAC addresses), the
    switches' own MACs, and each switch's name and freshness."""
    neighbors = [row for row in _query(NEIGHBORS) if row["port"]]
    uplinks = {(row["switch"], row["port"]) for row in neighbors if row["uplink"]}
    announced = {}
    for row in neighbors:
        # Many devices, cameras among them, give their MAC address as their LLDP name.
        named = {row["address"], endpoints.normalize(row["name"]), *row["macs"]} - {None}
        announced.setdefault((row["switch"], row["port"]), set()).update(named)
    return {
        "uplinks": uplinks,
        "doubtful": announced.keys() - uplinks,
        "announced": announced,
        "own": {row["mac"] for row in _query(OWN)},
        "switches": {
            row["address"]: {"name": row["name"], "fresh": bool(row["fresh"])}
            for row in _query(SWITCHES)
        },
    }
