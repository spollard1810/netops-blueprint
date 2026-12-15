"""Read complete recorder snapshots from the existing updater's view, never its base tables."""

import os
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

from .model import identifier, label

SQL = """
SELECT recorder, host(address) AS address, serial, checked, items
FROM netops.recorder_inventory
WHERE recorder = ANY(%s::text[])
"""


def _items(name, items):
    if not isinstance(items, list):
        raise ValueError("expected a complete inventory array")
    result = []
    ids = set()
    for item in items:
        key = label(item["external_id"])
        if key in ids:
            raise ValueError("duplicate external ID")
        ids.add(key)
        display = label(item.get("name") or key)
        address = item.get("address")
        if address is not None:
            address = str(ip_address(label(address, 253)))
        serial = item.get("serial")
        result.append(
            {
                "external_id": key,
                "name": f"{name}.{display}",
                "address": address,
                "serial": label(serial) if serial is not None else None,
                **({"site": identifier(item["site"])} if item.get("site") is not None else {}),
            }
        )
    return result


def snapshots(recorders, rows, now):
    sources = {name: {"status": "Unavailable", "checked": None, "items": []} for name in recorders}
    seen = set()
    for row in rows:
        name = row["recorder"]
        if name not in recorders:
            continue
        if name in seen:
            raise ValueError("multiple updater snapshots for one recorder")
        seen.add(name)
        pin = recorders[name]
        if row["address"] != pin["address"] or (pin.get("serial") and pin["serial"] != row["serial"]):
            continue
        checked = row["checked"]
        if not isinstance(checked, datetime) or not checked.tzinfo or checked > now:
            continue
        try:
            items = _items(name, row["items"])
        except (KeyError, TypeError, ValueError):
            continue
        sources[name] = {
            "items": items,
            "checked": checked.astimezone(UTC).isoformat(),
            "status": "Available" if now - checked <= timedelta(minutes=10) else "Cached",
        }
    return sources


def read(recorders):
    import psycopg
    from psycopg.rows import dict_row

    if not recorders:
        return {}
    with psycopg.connect(
        os.environ["UPDATER_DSN"],
        connect_timeout=4,
        row_factory=dict_row,
        options="-c default_transaction_read_only=on -c statement_timeout=4000",
    ) as conn:
        with conn.execute(SQL, (list(recorders),)) as cursor:
            return snapshots(recorders, cursor, datetime.now(UTC))
