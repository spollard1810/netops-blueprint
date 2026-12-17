"""Disposable PostgreSQL lab only. No live credentials, NMS or hardware required."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from netops import dispatch, inbox, refresh
from netops_inventory.model import Device

ROOT = Path(__file__).resolve().parents[1]
DSN = os.environ["LAB_DSN"]


def connect():
    info = conninfo_to_dict(DSN)
    if info.get("dbname") != "refresh_lab" or info.get("host") != "127.0.0.1" or not info.get("port"):
        raise ValueError("requires the disposable loopback refresh_lab container")
    return psycopg.connect(DSN, autocommit=True, row_factory=dict_row)


def targets(n):
    result = {}
    for i in range(n):
        d = Device(
            f"sw-{i}",
            f"10.20.{i // 250}.{i % 250 + 1}",
            "ios",
            f"s{i % 26}",
            "access",
            "Catalyst 9300-24T",
            str(i + 1),
        )
        t = inbox.Target(d, {"ports": ["GigabitEthernet1/0/2"], "serial": f"S{i}"}, "macsuck")
        result[t.key] = t
    return result


def events(db, assets):
    return db.execute("SELECT refresh.events('s0',%s::text[]) AS n", (assets,)).fetchone()["n"]


def burst(_):
    with connect() as c:
        c.execute("SET ROLE refresh_receiver")
        return events(c, ["sw-0"] * 250)


def install(db):
    for role in ["refresh_receiver", "refresh_operator", "refresh_worker", "refresh_monitor"]:
        if not db.execute("select 1 from pg_roles where rolname=%s", (role,)).fetchone():
            db.execute(psycopg.sql.SQL("CREATE ROLE {} NOLOGIN").format(psycopg.sql.Identifier(role)))
    for script in ["schema.sql", "grants.sql"]:
        db.execute((ROOT / "deploy/queue" / script).read_text())
    db.execute("TRUNCATE refresh.work")
    db.execute("""CREATE TABLE IF NOT EXISTS public.device(ip inet PRIMARY KEY, serial text, last_macsuck timestamp, last_arpnip timestamp);
                  CREATE TABLE IF NOT EXISTS public.admin(device inet,status text,action text);
                  TRUNCATE public.device,public.admin;
                  INSERT INTO public.device VALUES ('10.20.0.1','S0',now()-interval '1 hour',now()-interval '1 hour')""")


def exercise(db):
    scope = targets(1)
    target = next(iter(scope.values()))
    inbox.register(db, scope)
    with connect() as other:
        db.execute("SELECT pg_advisory_lock(721510,1)")
        assert not other.execute("SELECT pg_try_advisory_lock(721510,1) AS acquired").fetchone()[
            "acquired"
        ]
        db.execute("SELECT pg_advisory_unlock(721510,1)")
        other.execute("SET ROLE refresh_receiver")
        assert events(other, ["not-approved"]) == 0
        try:
            other.execute("SELECT refresh.operator('s0','sw-0','macsuck')")
        except psycopg.errors.InsufficientPrivilege:
            pass
        else:
            raise AssertionError("receiver could bypass debounce")
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(burst, range(8))) == 2000

    def state():
        return db.execute(
            "SELECT generation,claimed,due_at,lease,attempts,last_success,submitted,last_at,failure FROM refresh.work"
        ).fetchone()

    row = state()
    assert row["generation"] == 2000 and 15 <= (row["due_at"] - row["last_at"]).total_seconds() < 30
    db.execute("UPDATE refresh.work SET first_at=now()-interval '125 seconds'")
    events(db, ["sw-0"])
    assert state()["due_at"] <= datetime.now(UTC)
    with connect() as contender, db.transaction(force_rollback=True):
        db.execute("SELECT FROM refresh.work FOR UPDATE")
        assert not inbox.claim(contender, 2, 1)
    db.execute("SET ROLE refresh_worker")
    first = inbox.claim(db, 2, 1)[0]
    assert not inbox.claim(db, 2, 1)
    db.execute("RESET ROLE")
    events(db, ["sw-0"])
    inbox.complete(db, [first["lease"]])
    row = state()
    assert row["generation"] == row["claimed"] + 1 and row["due_at"] and not row["lease"]
    assert not inbox.claim(db, 1, 1)
    db.execute("UPDATE refresh.work SET not_before=now(),due_at=now()")
    second = inbox.claim(db, 1, 1)[0]
    inbox.complete(db, [first["lease"]])
    assert state()["lease"] == second["lease"]
    db.execute("UPDATE refresh.work SET expires=now()-interval '1 second'")
    with (
        patch.dict(os.environ, NETDISCO_DSN=DSN, NETDISCO_TIMEZONE="UTC", REFRESH_INBOX_DSN=DSN),
        patch("netops.dispatch._submit") as submit,
        patch("netops.dispatch._eligible", side_effect=lambda batch: {r["lease"] for r, _ in batch}),
    ):

        def cycle():
            return dispatch.cycle(db, scope, 2, 1, 20)

        db.execute("INSERT INTO public.admin VALUES ('10.20.0.1','running','macsuck')")
        assert cycle() == 0 and not state()["lease"]
        assert state()["attempts"] == 0 and state()["failure"] == "native-busy"
        submit.assert_not_called()
        db.execute("TRUNCATE public.admin")
        db.execute("UPDATE refresh.work SET not_before=now()")
        assert inbox.claim(db, 1, 1)
        db.execute("UPDATE refresh.work SET expires=now()-interval '1 second'")
        cycle()
        assert state()["attempts"] == 1 and state()["failure"] == "unconfirmed"
        for attempt in (2, 3):
            db.execute("UPDATE refresh.work SET not_before=now()")
            lease = inbox.claim(db, 1, 1)[0]["lease"]
            inbox.defer(db, [lease], "unconfirmed", 30, failed=True)
            assert state()["attempts"] == attempt
        assert events(db, ["sw-0"]) == 0
        db.execute("UPDATE refresh.work SET attempts=0,not_before=now()")
        db.execute(
            "INSERT INTO public.admin SELECT '192.0.2.1','queued','macsuck' FROM generate_series(1,20)"
        )
        assert cycle() == 0 and not state()["lease"]
        db.execute("TRUNCATE public.admin")
        db.execute("INSERT INTO public.admin VALUES ('10.20.0.1','queued','macsuck')")
        assert cycle() == 0 and not state()["lease"]
        submit.assert_not_called()
        db.execute("TRUNCATE public.admin")
        db.execute("UPDATE refresh.work SET not_before=now()")
        assert refresh.enqueue(target.device, target.pin, "operator")["status"] == "requested"
        assert cycle() == 1 and state()["lease"]
        submit.assert_called_once_with([{"device": "10.20.0.1", "action": "macsuck"}])
        assert cycle() == 0 and state()["lease"]
        events(db, ["sw-0"])
        db.execute("UPDATE public.device SET last_macsuck=now() AT TIME ZONE 'UTC'")
        assert cycle() == 0 and not state()["lease"] and state()["due_at"]
        assert state()["last_success"] and state()["submitted"] == 1
        db.execute("UPDATE refresh.work SET due_at=now(),not_before=now()")
        assert cycle() == 0 and state()["due_at"] is None
        assert submit.call_count == 1
    db.execute("UPDATE refresh.work SET last_at=now(),due_at=now(),not_before=now()")
    with (
        patch.dict(os.environ, NETDISCO_DSN=DSN),
        patch("netops.dispatch._eligible", return_value=set()),
        patch("netops.dispatch._submit") as submit,
    ):
        assert dispatch.cycle(db, scope, 2, 1, 20) == 0 and state()["attempts"] == 3
        submit.assert_not_called()
    db.execute("TRUNCATE refresh.work")
    gateway = inbox.Target(target.device, dict(target.pin, gateway=True, ports=[]), "arpnip")
    both = {**scope, gateway.key: gateway}
    inbox.register(db, both)
    db.execute("UPDATE refresh.work SET due_at=now(),first_at=now(),last_at=now()")
    db.execute("SELECT refresh.operator('s0','sw-0','arpnip')")
    first = inbox.claim(db, 3, 3)
    assert len(first) == 1 and first[0]["action"] == "arpnip" and not inbox.claim(db, 3, 3)
    inbox.complete(db, [first[0]["lease"]])
    assert inbox.claim(db, 3, 3)[0]["action"] == "macsuck"
    print(
        "Passed: producer roles, concurrency, debounce, skipped locks, generation, fencing, recovery, pressure, confirmation"
    )


def benchmark(db):
    db.execute("TRUNCATE refresh.work")
    scope = targets(1300)
    inbox.register(db, scope, 300)
    first = db.execute("SELECT asset,slot,next_poll FROM refresh.work ORDER BY asset").fetchall()
    inbox.register(db, scope, 300)
    assert (
        first == db.execute("SELECT asset,slot,next_poll FROM refresh.work ORDER BY asset").fetchall()
    )
    assert len({r["slot"] % 300 for r in first}) > 260
    # Hold the SQL clock constant; the next real one-second slot may start during this test.
    with db.transaction():
        db.execute("UPDATE refresh.work SET next_poll=now()-interval '3 hours'")
        assert inbox.tick(db) == 1300 and inbox.tick(db) == 0
    db.execute("VACUUM ANALYZE refresh.work")
    start = perf_counter()
    claimed = inbox.claim(db, 16, 3)
    print(
        "claims",
        len(claimed),
        "active sites",
        len({r["site"] for r in claimed}),
        "claim_ms",
        round((perf_counter() - start) * 1000, 2),
    )
    assert len(claimed) == len({r["site"] for r in claimed}) == 16
    followup = inbox.claim(db, 16, 1)
    assert len(followup) == 10 and not {r["site"] for r in claimed}.intersection(
        r["site"] for r in followup
    )
    db.execute("TRUNCATE refresh.work")
    inbox.register(db, scope)
    db.execute("VACUUM ANALYZE refresh.work")
    times = []
    for _ in range(50):
        start = perf_counter()
        assert dispatch.cycle(db, scope, 2, 1, 20) == 0
        times.append((perf_counter() - start) * 1000)
    print("idle_median_ms", round(median(times), 3))
    start = perf_counter()
    db.execute(
        "DO $$ BEGIN FOR i IN 1..1000 LOOP PERFORM refresh.events('s0',ARRAY['sw-0']); END LOOP; END $$"
    )
    individual = (perf_counter() - start) * 1000
    times = []
    for _ in range(5):
        start = perf_counter()
        db.execute("SELECT refresh.events('s0',array_fill('sw-0'::text,ARRAY[1000]))")
        times.append((perf_counter() - start) * 1000)
    print(
        "1000 individual calls ms",
        round(individual, 2),
        "1000 in one batch median ms",
        round(median(times), 2),
    )
    start = perf_counter()
    assert events(db, [f"sw-{26 * (i % 50)}" for i in range(10000)]) == 10000
    print("10000 events across 50 switches ms", round((perf_counter() - start) * 1000, 2))
    metrics = db.execute("SELECT * FROM refresh.metrics").fetchone()
    assert metrics["pending"] == 50 and metrics["signals"] == 16000
    print(metrics)
    assert not inbox.claim(db, 16, 3)  # still dampened
    db.execute("UPDATE refresh.work SET due_at=now() WHERE due_at IS NOT NULL")
    assert len(inbox.claim(db, 16, 3)) == 3
    assert not inbox.claim(db, 16, 3)


if __name__ == "__main__":
    with connect() as db:
        install(db)
        exercise(db)
        benchmark(db)
