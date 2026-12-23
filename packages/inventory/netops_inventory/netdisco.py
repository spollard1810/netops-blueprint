import os
import re
from datetime import UTC, datetime
from itertools import batched

from .model import Facts, load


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


def device_facts(device, now=None):
    """Model, serial, OS version and port names as discovered by Netdisco for one exact address.

    Stale means `device.last_discover` is older than NETDISCO_FACTS_MAX_AGE seconds (default
    172800, two daily discovery cycles). Missing, stale or incomplete discovery raises; it never
    yields empty or partial facts.
    """
    rows = query(
        """SELECT d.model, d.serial, d.os_ver, d.last_discover AT TIME ZONE %s AS discovered,
                  ARRAY(SELECT p.port FROM device_port p WHERE p.ip=d.ip ORDER BY p.port) AS ports
           FROM device d WHERE d.ip=%s::inet""",
        (os.getenv("NETDISCO_TIMEZONE", "UTC"), device.address),
    )
    return facts_from_row(
        rows, now or datetime.now(UTC), int(os.getenv("NETDISCO_FACTS_MAX_AGE", "172800"))
    )


def facts_from_row(rows, now, max_age):
    if len(rows) != 1:
        raise ValueError("Netdisco has not discovered this address")
    row = rows[0]
    seen = row["discovered"]
    if isinstance(seen, str):
        seen = datetime.fromisoformat(seen)
    if seen is None:
        raise ValueError("Netdisco has no completed discovery for this device")
    if seen.utcoffset() is None:
        raise ValueError("Netdisco observation needs an explicit time zone")
    if not 0 <= (now - seen).total_seconds() <= max_age:
        raise ValueError("Netdisco discovery is stale")
    if not all(isinstance(row[k], str) and row[k].strip() for k in ("model", "serial", "os_ver")):
        raise ValueError("Netdisco discovery is incomplete")
    if not row["ports"]:
        raise ValueError("Netdisco has no ports for this device")
    return Facts(
        row["model"].strip(), row["serial"].strip(), row["os_ver"].strip(), tuple(row["ports"])
    )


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


def history(value, devices, sample=None):
    key = mac(value)
    return sightings([key], devices, load(sample) if sample is not None else None)[key]


def neighbors(devices, sample=None):
    names = {d.address: d.name for d in devices if d.address}
    transit = {(d.address, p) for d in devices for p in d.transit_ports}
    addresses = list(names)
    rows = (
        load(sample)["links"]
        if sample
        else query(
            """SELECT host(ip) AS ip, port, host(remote_ip) AS remote, remote_port
        FROM device_port WHERE ip=ANY(%s::inet[]) AND remote_ip=ANY(%s::inet[])
        AND remote_port IS NOT NULL""",
            (addresses, addresses),
        )
    )
    links = set()
    for row in rows:
        if row["ip"] not in names or row["remote"] not in names:
            continue
        if (row["ip"], row["port"]) in transit or (row["remote"], row["remote_port"]) in transit:
            continue
        a = (names[row["ip"]], row["port"])
        b = (names[row["remote"]], row["remote_port"])
        if a[0] != b[0]:
            links.add(tuple(sorted((a, b))))
    return [{"a": list(a), "b": list(b)} for a, b in sorted(links)]
