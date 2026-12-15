"""Single collector owns database writes; readers share its last complete snapshot."""

import logging
import os
from datetime import UTC, datetime
from itertools import batched
from threading import Event

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from netops_inventory import cameras, netdisco

from . import connectivity
from .fleet import Fleet


def connect():
    return psycopg.connect(
        os.environ["CAMERA_DSN"],
        connect_timeout=4,
        row_factory=dict_row,
        options="-c statement_timeout=4000 -c default_transaction_read_only=off",
    )


class History:
    def __init__(self):
        self.previous = {}
        self.locations = {}

    def restore(self, rows, checked):
        current = {r["mac"]: r for r in rows if r["mac"]}
        new = current.keys() - self.previous.keys()
        changes = [row for key, row in current.items() if self.previous.get(key) != row]
        if new or changes:
            with connect() as conn:
                for batch in batched(new, 500):
                    for saved in conn.execute(
                        "SELECT mac::text AS mac,location FROM netops.camera WHERE mac=ANY(%s::macaddr[]) AND seen IS NOT NULL",
                        (list(batch),),
                    ):
                        self.locations[saved["mac"]] = saved["location"]
                for batch in batched(changes, 500):
                    conn.execute("SELECT netops.observe(%s,%s)", (Jsonb(batch), checked))
        self.previous = current
        max_age = int(os.getenv("MAC_MAX_AGE", "900"))
        for key in self.locations.keys() - current.keys():
            del self.locations[key]
        result = []
        for row in rows:
            key = row["mac"]
            last = row["last"]
            saved = self.locations.get(key)
            if (
                last
                and last["seen"]
                and datetime.fromisoformat(last["seen"]) <= checked
                and (
                    not saved
                    or datetime.fromisoformat(last["seen"]) > datetime.fromisoformat(saved["seen"])
                )
            ):
                self.locations[key] = saved = last
            if saved:
                age = (checked - datetime.fromisoformat(saved["seen"])).total_seconds()
                last = dict(saved, stale=not 0 <= age <= max_age)
            else:
                last = None
            result.append(dict(row, last=last))
        return result


def collect(devices, registry, sources, checks, history=None, sample=None):
    inventory = cameras.inventory_rows(registry, sources, sample)
    rows = cameras.correlate(devices, inventory, sample)
    if history is not None:
        rows = history.restore(rows, datetime.now(UTC))
    power = netdisco.port_power(rows, devices, sample)
    targets = connectivity.available_checks(checks, sources)
    for row in rows:
        last = row["last"]
        if last and "multiple active locations" not in row["issues"]:
            row["poe"] = power.get((last["switch"], last["port"]))
        address = targets.get((row["recorder"], row["external_id"]))
        row["http_enabled"] = bool(address and address == row["address"])
    return Fleet(rows)


def refresh(devices, registry, stop: Event, cache, checks, interval):
    history = History() if os.getenv("CAMERA_DSN") else None
    while not stop.is_set():
        sources = cache.get("recorders")
        if sources is None:
            stop.wait(1)
            continue
        try:
            snapshot = collect(devices, registry, sources, checks, history)
            if sources is cache.get("recorders"):
                cache["fleet"] = snapshot
        except (psycopg.Error, ValueError, KeyError, OSError) as exc:
            logging.error("Camera refresh failed: %s", type(exc).__name__)
        stop.wait(interval)
