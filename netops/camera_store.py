"""Single tracker process refreshes authorized cameras independently of dashboard activity."""

import logging
import os
from datetime import UTC, datetime
from threading import Event

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import cameras
from .netdisco import mac

ORDERS = {"name": "lower(name),mac", "seen": "seen DESC NULLS LAST,mac", "mac": "mac"}


def connect():
    return psycopg.connect(
        os.environ["CAMERA_DSN"],
        connect_timeout=4,
        row_factory=dict_row,
        options="-c statement_timeout=4000 -c default_transaction_read_only=off",
    )


def observe(rows, checked):
    rows = [row for row in rows if row["mac"]]
    if not rows:
        return
    for row in rows:
        last = row["last"]
        if last and (not last["seen"] or datetime.fromisoformat(last["seen"]) > checked):
            row["last"] = None
    with connect() as conn:
        conn.execute("SELECT netops.observe(%s,%s)", (Jsonb(rows), checked))


def fleet(keys, order="name", search=""):
    predicate = "mac=ANY(%s::macaddr[])"
    params = [keys]
    if search:
        try:
            key = mac(search)
        except ValueError:
            predicate += " AND lower(name) LIKE %s ESCAPE '!'"
            params.append(search.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%")
        else:
            predicate += " AND mac=%s::macaddr"
            params.append(key)
    with connect() as conn:
        results = conn.execute(
            "SELECT status,location,checked,seen FROM netops.camera WHERE "
            + predicate
            + " ORDER BY "
            + ORDERS[order],
            params,
        ).fetchall()
    now = datetime.now(UTC)
    max_age = int(os.getenv("MAC_MAX_AGE", "900"))
    rows = []
    for result in results:
        row = result["status"]
        last = result["location"]
        if last:
            last["stale"] = not 0 <= (now - result["seen"]).total_seconds() <= max_age
        row["last"] = last
        if (now - result["checked"]).total_seconds() > 90:
            row["issues"].append("collector overdue")
        rows.append(row)
    return rows


def refresh(devices, registry, stop: Event, cache):
    while not stop.is_set():
        try:
            if "recorders" in cache:
                inventory = cameras.inventory_rows(registry, cache["recorders"])
                rows = cameras.correlate(devices, inventory)
                observe(rows, datetime.now(UTC))
                cache["inventory"] = inventory
        except (psycopg.Error, ValueError, KeyError, OSError) as exc:
            logging.error("Camera refresh failed: %s", type(exc).__name__)
        stop.wait(5)
