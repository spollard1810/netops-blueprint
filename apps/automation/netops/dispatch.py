"""Optional single-leader inbox pump. Netdisco owns device I/O; no switch credentials here."""

import argparse
import logging
import os
import time
from collections import defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from requests import RequestException

from netops_inventory import netdisco, source

from . import bootstrap, inbox
from .netbox import NetBox

# Queue timestamps and observation timestamps are wall-clock values in Netdisco.
# A successful walk started after the claim is completion; an HTTP receipt isn't.
OBSERVATIONS = """
SELECT host(d.ip) AS address,d.serial, d.last_macsuck AT TIME ZONE %s AS macsuck,
       d.last_arpnip AT TIME ZONE %s AS arpnip,
       EXISTS(SELECT FROM admin a WHERE a.device=d.ip AND a.status IN ('queued','running')
              AND a.action IN ('macsuck','arpnip')) AS busy
FROM device d WHERE d.ip=ANY(%s::inet[])
"""


def _observations(addresses):
    zone = os.getenv("NETDISCO_TIMEZONE", "UTC")
    rows = netdisco.query(OBSERVATIONS, (zone, zone, list(addresses)))
    return {row["address"]: row for row in rows}


def _identity(target, observations):
    row = observations.get(target.device.address)
    if row and row["serial"] == target.pin["serial"]:
        return row.get(target.action)
    return None


def _eligible(batch):
    api = NetBox()
    names = [target.device.name for _, target in batch]
    page = api.api(
        "GET",
        "dcim/devices",
        params={
            "name": names,
            "limit": 2 * len(names),
            "fields": "name,serial,status,site,role,device_type,tags,primary_ip4,primary_ip6",
        },
    )
    if page["next"] or page["count"] != len(page["results"]):
        raise ValueError("incomplete NetBox response")
    records = {}
    for row in page["results"]:
        name = row["name"]
        records[name] = None if name in records else row
    if records.keys() - set(names):
        raise ValueError("unexpected NetBox response")
    allowed = set()
    for work, target in batch:
        try:
            bootstrap.check_admission(target.device, target.pin, records.get(target.device.name))
        except ValueError:
            continue
        allowed.add(work["lease"])
    return allowed


def _submit(jobs):
    url = source.endpoint("NETDISCO_URL") + "/api/v1/queue/jobs"
    headers = {"Accept": "application/json", "Authorization": os.environ["NETDISCO_API_KEY"]}
    if not source.request("POST", url, headers=headers, json=jobs).json().get("success"):
        raise RuntimeError("Netdisco did not accept refreshes")


def _resolve(db, scope, items):
    valid = []
    rejected = []
    for row in items:
        t = scope.get((row["site"], row["asset"], row["action"]))
        if t is None or t.fingerprint != row["identity_hash"]:
            rejected.append(row["lease"])
        else:
            valid.append((row, t))
    inbox.defer(db, rejected, "scope", 0, blocked=True)
    return valid


def cycle(db, scope, capacity, per_site, high_water):
    ready = db.execute(inbox.READY).fetchone()
    if ready["tick"]:
        inbox.tick(db)
    active = (
        db.execute(
            "SELECT site,asset,action,identity_hash,lease,claimed_at,expires,now() AS stamp FROM refresh.work WHERE lease IS NOT NULL"
        ).fetchall()
        if ready["active"]
        else []
    )
    if active:
        current = _resolve(db, scope, active)
        observed = _observations(t.device.address for _, t in current)
        done = []
        expired = []
        busy = []
        for row, t in current:
            last = _identity(t, observed)
            if last and row["claimed_at"] <= last <= row["stamp"]:
                done.append(row["lease"])
            elif row["expires"] <= row["stamp"]:
                # Native work may still be queued. Release our slot without counting a
                # failure; the next preflight checks successful walk time and busy state.
                if observed.get(t.device.address, {}).get("busy"):
                    busy.append(row["lease"])
                else:
                    expired.append(row["lease"])
        inbox.complete(db, done)
        inbox.defer(db, busy, "native-busy", 30)
        inbox.defer(db, expired, "unconfirmed", 30, failed=True)
        active_count = len(current) - len(done) - len(expired) - len(busy)
    else:
        active_count = 0
    if active_count >= capacity or not (ready["tick"] or ready["pending"]):
        return 0
    depth = netdisco.query(
        "SELECT count(*) AS depth FROM admin WHERE status IN ('queued','running')", ()
    )[0]["depth"]
    limit = min(capacity - active_count, high_water - depth)
    if limit <= 0:
        return 0
    batch = _resolve(db, scope, inbox.claim(db, limit, per_site))
    if not batch:
        return 0
    # No database transaction spans either REST call. A crash leaves a fenced lease for recovery.
    observed = _observations(t.device.address for _, t in batch)
    allowed = _eligible(batch)
    now = db.execute("SELECT now() AS stamp").fetchone()["stamp"]
    blocked = []
    stale = []
    waiting = defaultdict(list)
    satisfied = []
    send = []
    for row, t in batch:
        lease = row["lease"]
        last = _identity(t, observed)
        if lease not in allowed or not last or last > now:
            blocked.append(lease)
        elif last >= row["last_at"]:
            satisfied.append(lease)
        elif observed[t.device.address]["busy"]:
            waiting[15].append(lease)
        elif (now - last).total_seconds() < row["min_gap"]:
            waiting[row["min_gap"] - int((now - last).total_seconds())].append(lease)
        elif (now - row["claimed_at"]).total_seconds() > 60:
            stale.append(lease)
        else:
            send.append((lease, {"device": t.device.address, "action": t.action}))
    inbox.defer(db, blocked, "identity-or-baseline", 0, blocked=True)
    inbox.defer(db, stale, "slow-preflight", 30)
    inbox.complete(db, satisfied)
    for delay, leases in waiting.items():
        inbox.defer(db, leases, "busy-or-cooldown", delay)
    if send:
        _submit([job for _, job in send])
        db.execute(
            "UPDATE refresh.work SET submitted=submitted+1 WHERE lease=ANY(%s::bigint[])",
            ([lease for lease, _ in send],),
        )
    if blocked or stale:
        logging.warning("Held %d ineligible keys and %d slow preflights", len(blocked), len(stale))
    return len(send)


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("register", "once", "serve", "status"))
    parser.add_argument("--root", type=Path, default=Path("inventory"))
    parser.add_argument(
        "--period", type=int, help="register stable periodic slots instead of native walks"
    )
    parser.add_argument("--capacity", type=int, default=2)
    parser.add_argument("--per-site", type=int, default=1)
    parser.add_argument("--high-water", type=int, default=20)
    parser.add_argument("--interval", type=int, default=5)
    args = parser.parse_args()
    if args.period is not None and args.command != "register":
        parser.error("period only applies at registration")
    if (
        not 1 <= args.per_site <= args.capacity <= min(args.high_water, 50)
        or not 1 <= args.interval <= 60
    ):
        parser.error("expected 1 <= per-site <= capacity <= min(high-water, 50) and 1..60s interval")
    with psycopg.connect(
        os.environ["REFRESH_INBOX_DSN"],
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=4,
        options="-c statement_timeout=5000 -c lock_timeout=2000",
    ) as db:
        if args.command == "status":
            print(db.execute("SELECT * FROM refresh.metrics").fetchone())
            return
        if not db.execute("SELECT pg_try_advisory_lock(721510,1) AS leader").fetchone()["leader"]:
            raise RuntimeError("another pump or registration is active")
        scope = inbox.targets(args.root)
        if args.command == "register":
            inbox.register(db, scope, args.period)
            print(f"Registered {len(scope)} approved refresh keys")
            return
        while True:
            count = cycle(db, scope, args.capacity, args.per_site, args.high_water)
            if count or args.command == "once":
                print(f"Submitted {count} jobs", flush=True)
            if args.command == "once":
                return
            time.sleep(args.interval)


if __name__ == "__main__":
    try:
        run()
    except (psycopg.Error, RequestException, KeyError, ValueError, RuntimeError, OSError) as exc:
        logging.error(
            "Dispatcher stopped: %s; inspect dependency health and inbox metrics", type(exc).__name__
        )
        raise SystemExit(1) from None
