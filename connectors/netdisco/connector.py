"""Netdisco: which MAC is on which port right now. Reads its database with the read-only login in NETDISCO_DSN.

Netdisco polls the switches; this never contacts one.
"""

import os
from pathlib import Path

from netops_inventory import mapping
from netops_inventory.endpoints import FIELDS

# A MAC is current when the switch's latest MAC table read still had it, or when it only went quiet: switches forget a
# silent device after minutes, but its link stays up. The address and names are the newest ones.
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
WHERE n.active AND (n.time_last >= d.last_macsuck
    OR (p.up = 'up' AND n.time_last AT TIME ZONE %(zone)s >= now() - make_interval(secs => %(quiet)s)))
"""
# Ports towards other network devices, and the port-channel their members belong to.
UPLINKS = """
SELECT host(ip) AS switch, port FROM device_port WHERE is_uplink
UNION SELECT host(ip), slave_of FROM device_port WHERE is_uplink AND slave_of IS NOT NULL
"""
OWN = "SELECT DISTINCT mac::text AS mac FROM device_port WHERE mac IS NOT NULL"
SWITCHES = """
SELECT host(ip) AS address, name, last_macsuck AT TIME ZONE %(zone)s >= now() - make_interval(secs => %(age)s) AS fresh
FROM device
"""


def load_mapping(overrides=None):
    fields = mapping.read(Path(__file__).with_name("mapping.yml"), "netdisco", overrides)
    return fields.require("mac", "switch", "port", "seen")


def _query(sql):
    import psycopg
    from psycopg.rows import dict_row

    parameters = {
        "zone": os.getenv("NETDISCO_TIMEZONE", "UTC"),
        # A switch not read for this long is unreachable: nothing on it may be called missing.
        "age": int(os.getenv("NETDISCO_MAX_AGE", "2400")),
        "quiet": int(os.getenv("NETDISCO_QUIET_AGE", "86400")),
    }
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
    """What else the location rules need: uplinks, the switches' own MACs, and each switch's name and freshness."""
    return {
        "uplinks": {(row["switch"], row["port"]) for row in _query(UPLINKS)},
        "own": {row["mac"] for row in _query(OWN)},
        "switches": {
            row["address"]: {"name": row["name"], "fresh": bool(row["fresh"])}
            for row in _query(SWITCHES)
        },
    }
