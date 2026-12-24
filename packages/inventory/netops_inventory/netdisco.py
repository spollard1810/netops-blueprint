import os
import re
from datetime import UTC, datetime
from itertools import batched



def mac(value):
    if not re.fullmatch(
        r"[0-9a-f]{12}|[0-9a-f]{2}([:-])[0-9a-f]{2}(?:\1[0-9a-f]{2}){4}|[0-9a-f]{4}(?:\.[0-9a-f]{4}){2}",
        value,
        re.I,
    ):
        raise ValueError("expected one complete MAC address")
    compact = re.sub("[-:.]", "", value.lower())
    return ":".join(compact[i : i + 2] for i in range(0, 12, 2))


def query(sql, params):
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(
        os.environ["NETDISCO_DSN"],
        connect_timeout=4,
        row_factory=dict_row,
        options="-c default_transaction_read_only=on -c statement_timeout=4000",
    ) as conn:
        return conn.execute(sql, params).fetchall()




def resolve_addresses(addresses, sample=None):
    """Return all recent active bindings for exact IPs, including conflicts across VRFs."""
    if not addresses:
        return {}
    if sample is not None:
        rows = sample.get("bindings", [])
    else:
        rows = query(
            """SELECT DISTINCT host(ip) AS ip, mac::text AS mac FROM node_ip
            WHERE ip=ANY(%s::inet[]) AND active IS TRUE
            AND time_last AT TIME ZONE %s BETWEEN now()-make_interval(secs => %s) AND now()""",
            (
                sorted(addresses),
                os.getenv("NETDISCO_TIMEZONE", "UTC"),
                int(os.getenv("MAC_MAX_AGE", "900")),
            ),
        )
    result = {}
    for row in rows:
        if row["ip"] in addresses:
            result.setdefault(row["ip"], set()).add(mac(row["mac"]))
    return result


def sightings(keys, devices, sample=None, *, fleet=False):
    """One bounded read for the whole fleet. Prioritize fresh active rows only for camera status."""
    grouped = {key: [] for key in keys}
    if not grouped:
        return grouped
    switches = {d.address: d for d in devices if d.address}
    wireless = {d.address for d in devices if d.platform in {"aruba-wlc", "aruba-ap"}}
    transit = {(d.address, port) for d in devices for port in d.transit_ports}
    now = datetime.now(UTC)
    max_age = int(os.getenv("MAC_MAX_AGE", "900"))
    limit = 2 if fleet else 30
    if sample is not None:
        for row in sample["nodes"]:
            key = mac(row["mac"])
            if key in grouped and row["switch"] in switches:
                grouped[key].append({**row, "mac": key})
    else:
        zone = os.getenv("NETDISCO_TIMEZONE", "UTC")
        sql = """SELECT requested.mac::text AS mac, observed.*
            FROM unnest(%s::macaddr[]) AS requested(mac)
            CROSS JOIN LATERAL (
                SELECT host(n.switch) AS switch, n.port, n.vlan, n.active, n.time_last AT TIME ZONE %s AS seen,
                       coalesce(p.is_uplink, false) AS uplink
                FROM node n LEFT JOIN device_port p ON p.ip=n.switch AND p.port=n.port
                WHERE n.mac=requested.mac AND n.switch=ANY(%s::inet[])
                ORDER BY (%s AND (coalesce(p.is_uplink, false)
                                  OR (host(n.switch)||'/'||n.port)=ANY(%s::text[]))),
                         (%s AND n.active IS TRUE AND n.time_last AT TIME ZONE %s
                          BETWEEN %s::timestamptz - make_interval(secs => %s) AND %s) DESC NULLS LAST,
                         n.time_last DESC NULLS LAST, n.switch, n.port, n.vlan LIMIT %s
            ) AS observed"""
        allowed = list(switches)
        excluded = [f"{ip}/{port}" for ip, port in transit]
        for batch in batched(grouped, 500):
            params = (
                list(batch),
                zone,
                allowed,
                fleet,
                excluded,
                fleet,
                zone,
                now,
                max_age,
                now,
                limit,
            )
            for row in query(sql, params):
                grouped[row["mac"]].append(row)
    for rows in grouped.values():
        for row in rows:
            device = switches[row["switch"]]
            row["device"] = device.name
            row["site"] = device.site
            if row["switch"] in wireless:
                row["attachment"] = "wireless"
            elif row.pop("uplink", False) or (row["switch"], row["port"]) in transit:
                row["attachment"] = "transit"
            seen = row["seen"]
            if isinstance(seen, str):
                seen = datetime.fromisoformat(seen)
            if seen is not None and seen.utcoffset() is None:
                raise ValueError("Netdisco observation needs an explicit time zone")
            row["seen"] = seen.astimezone(UTC).isoformat() if seen else None
            age = (now - seen).total_seconds() if seen else None
            row["stale"] = age is None or age < 0 or age > max_age
        # SQL bounds the result, but an outer query does not guarantee subquery ordering.
        rows.sort(
            key=lambda r: (
                not fleet or r.get("attachment") != "transit",
                bool(fleet and r["active"] and not r["stale"]),
                r["seen"] or "",
            ),
            reverse=True,
        )
        del rows[limit:]
    return grouped


def port_power(rows, devices, sample=None):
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
    if sample is not None:
        readings = sample.get("port_power", [])
    else:
        addresses, names = zip(*ports, strict=True)
        readings = query(
            """SELECT host(p.ip) AS switch, p.port, p.status,
                      d.last_discover AT TIME ZONE %s AS discovery
               FROM unnest(%s::inet[],%s::text[]) AS requested(ip,port)
               JOIN device_port_power p USING (ip,port)
               LEFT JOIN device d ON d.ip=p.ip""",
            (os.getenv("NETDISCO_TIMEZONE", "UTC"), list(addresses), list(names)),
        )
    return {(p["switch"], p["port"]): p for p in readings if (p["switch"], p["port"]) in ports}


