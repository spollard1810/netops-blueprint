import os
import re
from datetime import UTC, datetime

from .model import load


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


def history(value, devices, sample=None):
    key = mac(value)
    switches = {device.address: device.name for device in devices}
    if sample is not None:
        rows = [r for r in load(sample)["nodes"] if mac(r["mac"]) == key and r["switch"] in switches]
    else:
        rows = query(
            """SELECT host(switch) AS switch, port, vlan, active,
            time_last AT TIME ZONE %s AS seen FROM node
            WHERE mac=%s::macaddr AND switch=ANY(%s::inet[])
            ORDER BY time_last DESC NULLS LAST, switch, port, vlan LIMIT 30""",
            (os.getenv("NETDISCO_TIMEZONE", "UTC"), key, list(switches)),
        )
    for row in rows:
        row["device"] = switches[row["switch"]]
        seen = row["seen"]
        if isinstance(seen, str):
            seen = datetime.fromisoformat(seen)
        row["seen"] = seen.isoformat() if seen else None
        age = (datetime.now(UTC) - seen).total_seconds() if seen else None
        row["stale"] = age is None or age < 0 or age > int(os.getenv("MAC_MAX_AGE", "900"))
    return rows


def neighbors(devices, sample=None):
    names = {d.address: d.name for d in devices}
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
        a = (names[row["ip"]], row["port"])
        b = (names[row["remote"]], row["remote_port"])
        if a[0] != b[0]:
            links.add(tuple(sorted((a, b))))
    return [{"a": list(a), "b": list(b)} for a, b in sorted(links)]
