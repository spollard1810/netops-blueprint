"""Site coverage through a stalled poll and recovery, on synthetic sites in memory: `python -m lab.capacity_check`.

Runs the real location rules (netops_inventory.endpoints) and the real "Netdisco cannot keep up" rule
(tools.setup.upkeep.behind). Without arguments it runs no NetBox, Netdisco or database, so it says nothing about their
capacity.

`--postgres`, only in an empty disposable lab/vm.sh guest: what PostgreSQL costs for Netdisco's tables at 1,300 synthetic
switches. It creates its own database, lets the pinned Netdisco image create the schema, writes the rows itself and reads
them with the real connector. No Netdisco worker runs and no switch is polled, so it says nothing about how fast Netdisco
polls or catches up (docs/scale.md, Capacity qualification). There is no database address to pass.
`python -m lab.release_capacity` is the release gate on the same database.
"""

import os
import re
import secrets
import subprocess
import sys
import time
from datetime import UTC, datetime
from ipaddress import IPv4Address
from itertools import islice
from pathlib import Path

from netops_inventory import endpoints
from tools.setup.upkeep import behind

# Site: (switches, whether a stall of the whole site is enough for `behind` to report it).
SITES = {
    "synthetic-hq": (24, True),
    "synthetic-campus": (12, True),
    "synthetic-branch": (3, False),
    "synthetic-kiosk": (1, False),
}
PORTS = 48
UPLINK = "Up1"
LIMIT = 2400  # seconds, the default NETDISCO_MAX_AGE
HEALTHY, STALLED = 600, 3000  # synthetic seconds since a switch was last read; nothing waits
SEEN = datetime(2026, 12, 27, 15, tzinfo=UTC)

# --postgres
SERVICES = Path(__file__).resolve().parents[1] / "deploy/compose/services"
GRANTS = SERVICES.parent / "netdisco/grants.sql"
NAME = f"netops-capacity-{secrets.token_hex(6)}"
SWITCHES, SITE = (
    1300,
    25,
)  # switches, and switches per site; the first of a site is its distribution switch
BATCHES = 4  # catch-up steps, each a quarter of the sites
MISSED = 6  # queued reads per switch after an hour without collection
ROUNDS, MOVES = 36, 62  # full rereads after catch-up, and endpoints (0.1 %) that change port in each
TABLES = ("device", "device_port", "node", "node_ip", "admin")

# Endpoint n is on port n % PORTS of switch n / PORTS. Every switch but a site's first is also seen on that one's downlink.
# %% is a modulo: psycopg reads a single % as a parameter.
LOAD = (
    """
    INSERT INTO device (ip, name, serial, last_discover, last_macsuck)
    SELECT '10.255.0.0'::inet + s, 'synthetic-' || s, 'SYN-' || s,
           LOCALTIMESTAMP - interval '1 hour', LOCALTIMESTAMP - interval '1 hour'
    FROM generate_series(0, %(switches)s - 1) s
    """,
    """
    INSERT INTO device_port (ip, port, type, up, up_admin, is_uplink)
    SELECT '10.255.0.0'::inet + s, 'Gi1/0/' || p, 'ethernetCsmacd', 'up', 'up', false
    FROM generate_series(0, %(switches)s - 1) s, generate_series(1, %(ports)s) p
    """,
    """
    INSERT INTO device_port (ip, port, type, up, up_admin, is_uplink, remote_ip, remote_port)
    SELECT '10.255.0.0'::inet + (s - s %% %(site)s), 'Te1/1/' || (s %% %(site)s), 'ethernetCsmacd', 'up', 'up', true,
           '10.255.0.0'::inet + s, 'Te1/1/49'
    FROM generate_series(0, %(switches)s - 1) s WHERE s %% %(site)s != 0
    """,
    """
    INSERT INTO node (mac, switch, port, vlan, active, time_first, time_recent, time_last)
    SELECT ('02' || lpad(to_hex(n), 10, '0'))::macaddr, '10.255.0.0'::inet + n / %(ports)s,
           'Gi1/0/' || (n %% %(ports)s + 1), '110', true,
           LOCALTIMESTAMP - interval '1 hour', LOCALTIMESTAMP - interval '1 hour', LOCALTIMESTAMP - interval '1 hour'
    FROM generate_series(0, %(switches)s::int * %(ports)s - 1) n
    """,
    """
    INSERT INTO node (mac, switch, port, vlan, active, time_first, time_recent, time_last)
    SELECT mac, '10.255.0.0'::inet + (s - s %% %(site)s), 'Te1/1/' || (s %% %(site)s), vlan, true,
           time_first, time_recent, time_last
    FROM (SELECT *, switch - '10.255.0.0'::inet AS s FROM node) n WHERE s %% %(site)s != 0
    """,
    """
    INSERT INTO node_ip (mac, ip, active, time_first, time_last)
    SELECT ('02' || lpad(to_hex(n), 10, '0'))::macaddr, '10.0.0.0'::inet + n, true,
           LOCALTIMESTAMP - interval '1 hour', LOCALTIMESTAMP - interval '1 hour'
    FROM generate_series(0, %(switches)s::int * %(ports)s - 1) n
    """,
)
# One read of the switches in `quarters`: what was on them is seen again, in one transaction.
REREAD = (
    """
    UPDATE device SET last_macsuck = LOCALTIMESTAMP
    WHERE (ip - '10.255.0.0'::inet) / %(site)s %% %(batches)s = ANY(%(quarters)s)
    """,
    """
    UPDATE node SET time_recent = LOCALTIMESTAMP, time_last = LOCALTIMESTAMP
    WHERE active AND (switch - '10.255.0.0'::inet) / %(site)s %% %(batches)s = ANY(%(quarters)s)
    """,
)
# Endpoints `first` to `last` change from port Gi1/0/x to Gi2/0/x; the old row stays as history.
MOVE = """
WITH left_port AS (
    UPDATE node SET active = false
    WHERE mac = ANY(SELECT ('02' || lpad(to_hex(n), 10, '0'))::macaddr
                    FROM generate_series(%(first)s::int, %(last)s::int) n)
      AND port LIKE 'Gi1/%%'
    RETURNING mac, switch, replace(port, 'Gi1/', 'Gi2/') AS port, vlan),
new_ports AS (
    INSERT INTO device_port (ip, port, type, up, up_admin, is_uplink)
    SELECT switch, port, 'ethernetCsmacd', 'up', 'up', false FROM left_port)
INSERT INTO node (mac, switch, port, vlan, active, time_first, time_recent, time_last)
SELECT mac, switch, port, vlan, true, LOCALTIMESTAMP, LOCALTIMESTAMP, LOCALTIMESTAMP
FROM left_port
"""


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")


def reconcile(known, sightings, ages, uplinks):
    """One run over records held in memory: (records afterwards, MACs per kind of change, seconds it took).

    Storing the changes is this check's own stand-in for the NetBox plugin, which also forgets old missing rows.
    """
    started = time.perf_counter()
    polled = {switch for switch, age in ages.items() if age <= LIMIT}
    located = endpoints.locate(sightings, uplinks, own=set())
    endpoints.hold(known, located)
    changes = endpoints.compare(known, located, polled)
    records = dict(known)
    for kind in ("new", "moved", "changed"):
        for mac in changes[kind]:
            sighting = located[mac]
            records[mac] = {key: sighting[key] for key in ("switch", "port", "vlan")} | {
                "status": endpoints.state(sighting, polled)
            }
    for kind in (endpoints.MISSING, endpoints.STALE):
        for mac in changes[kind]:
            records[mac] = records[mac] | {"status": kind}
    return records, changes, time.perf_counter() - started


def changed(**kinds):
    """What `compare` should report, as sets."""
    return {kind: set() for kind in ("new", "moved", "changed", "missing", "stale")} | kinds


def as_sets(changes):
    return {kind: set(macs) for kind, macs in changes.items()}


def places(records):
    return {mac: (row["switch"], row["port"], row["vlan"]) for mac, row in records.items()}


def coverage(records):
    """(switches with a current endpoint, current endpoints)"""
    current = [row["switch"] for row in records.values() if row["status"] == endpoints.ACTIVE]
    return len(set(current)), len(current)


def count(records, status):
    return sum(row["status"] == status for row in records.values())


def report(label, records, switches, total, expected, seconds):
    seen_switches, current = coverage(records)
    print(
        f"{label}: switches current {seen_switches}/{switches} (expected {expected[0]}), "
        f"endpoints current {current}/{total} (expected {expected[1]}), "
        f"stale/unknown {count(records, endpoints.STALE)}, "
        f"missing {count(records, endpoints.MISSING)}, {seconds * 1000:.1f} ms"
    )


def docker(*args, env=None):
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, env=os.environ | (env or {}), timeout=600
    )
    if done.returncode:
        detail = done.stderr.strip()
        for secret in (env or {}).values():
            detail = detail.replace(secret, "[redacted]")
        raise SystemExit(f"FAIL docker {args[0]}: {detail[-2000:]}")
    return done.stdout.strip()


def image(service, key):
    """The image pinned in deploy/compose/services. It must already be in the guest."""
    found = re.search(
        rf"^{key}: &\S+ (\S+@sha256:[0-9a-f]{{64}})$", (SERVICES / service).read_text(), re.M
    )
    if not found:
        raise SystemExit(f"FAIL no pinned image {key} in {service}")
    return found[1]


def deploy_schema(password, database):
    """Let the pinned Netdisco image create its schema in the empty database `database`."""
    docker(
        "run", "--rm", "--pull", "never", "--name", f"{NAME}-schema", "--network", NAME,
        "-e", "NETDISCO_HOME=/home/netdisco", "-e", "NETDISCO_DB_HOST=db", "-e", f"NETDISCO_DB_NAME={database}",
        "-e", "NETDISCO_DB_PORT=5432", "-e", "NETDISCO_DB_USER=netdisco", "-e", "NETDISCO_DB_PASS",
        "-e", "NETDISCO_DB_DEPLOY_CONTAINER=1", "--entrypoint", "/home/netdisco/bin/localenv",
        image("netdisco.yaml", "x-nd-backend-image"), "/home/netdisco/bin/netdisco-db-deploy",
        env={"NETDISCO_DB_PASS": password},
    )  # fmt: skip


def address_of(container):
    address = docker(
        "inspect", "-f", '{{(index .NetworkSettings.Networks "' + NAME + '").IPAddress}}', container
    )
    # Never let a missing container address select libpq's default socket or host.
    return str(IPv4Address(address))


def start_database(password):
    """A new PostgreSQL with Netdisco's own schema on an internal network, no published port. Returns its address."""
    postgres = image("postgres.yaml", "x-pg-image")
    docker("network", "create", "--internal", NAME)
    docker(
        "run", "-d", "--pull", "never", "--name", f"{NAME}-db", "--network", NAME, "--network-alias", "db",
        "--memory", "2048m", "--cpus", "1.5", "--shm-size", "256m",
        "-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_USER=netdisco", "-e", "POSTGRES_DB=netdisco",
        postgres, "postgres", "-c", "shared_buffers=384MB", "-c", "max_wal_size=1GB",
        env={"POSTGRES_PASSWORD": password},
    )  # fmt: skip
    deadline = time.monotonic() + 60
    # The first, temporary server of a new volume listens on no TCP port.
    while subprocess.run(
        ["docker", "exec", f"{NAME}-db", "pg_isready", "-q", "-h", "127.0.0.1", "-U", "netdisco"],
        timeout=10,
    ).returncode:
        if time.monotonic() > deadline:
            raise SystemExit("FAIL PostgreSQL did not start")
        time.sleep(1)
    deploy_schema(password, "netdisco")
    expect("internal network", docker("network", "inspect", "-f", "{{.Internal}}", NAME), "true")
    return address_of(f"{NAME}-db")


def write(db, statements, **values):
    """Run `statements` in one transaction. Returns (seconds, rows changed by the last one)."""
    started = time.perf_counter()
    with db.transaction():
        for statement in statements:
            rows = db.execute(statement, values).rowcount
    return time.perf_counter() - started, rows


def size(db, label, since):
    """Print what the database holds now and the write-ahead log written since `since`; returns (bytes, log position)."""
    total, position, wal = db.execute(
        "SELECT pg_database_size(current_database()), pg_current_wal_lsn()::text, "
        "pg_wal_lsn_diff(pg_current_wal_lsn(), %s::pg_lsn)::bigint",
        (since,),
    ).fetchone()
    tables = ", ".join(
        f"{name} {db.execute('SELECT pg_total_relation_size(%s::regclass)', (name,)).fetchone()[0] / 2**20:.1f}"
        for name in TABLES
    )
    print(f"{label}: database {total / 2**20:.1f} MiB ({tables}), WAL written {wal / 2**20:.1f} MiB")
    return total, position


def read_back(db, label, home, current):
    """Read as production does (connector, location rules, health rule) and check against what was written.

    Returns what was observed."""
    from connectors.netdisco import connector

    started = time.perf_counter()
    fields = connector.load_mapping("none")
    rows = connector.records(connector.read(fields)[0], fields)
    around = connector.topology()
    located = endpoints.locate(rows, around["uplinks"], around["own"], around["doubtful"])
    seconds = time.perf_counter() - started
    polled = {switch for switch, info in around["switches"].items() if info["fresh"]}
    active = sum(endpoints.state(sighting, polled) == endpoints.ACTIVE for sighting in located.values())
    expect(f"{label}: endpoint count", len(located), len(home))
    for mac, sighting in located.items():
        actual = sighting["switch"], sighting["port"]
        if actual != home.get(mac):
            expect(f"{label}: location of {mac}", actual, home.get(mac))
    expect(f"{label}: current endpoints", active, current)
    # The query of tools.setup.upkeep.polling.
    ages = [
        age
        for (age,) in db.execute("SELECT extract(epoch FROM now() - last_macsuck)::bigint FROM device")
    ]
    queued, oldest = db.execute(
        "SELECT count(*), coalesce(extract(epoch FROM LOCALTIMESTAMP - min(entered))::bigint, 0) "
        "FROM admin WHERE status = 'queued'"
    ).fetchone()
    print(
        f"{label}: queued rows {queued} (oldest {oldest} s), oldest reading {max(ages)} s, "
        f"endpoints current {active}/{len(home)}, connector read {seconds:.2f} s; "
        f"health page: {behind(ages, LIMIT) or 'nothing'}"
    )
    return {
        "queued": queued,
        "oldest_s": oldest,
        "warning": behind(ages, LIMIT),
        "switches": len(ages),
        "endpoints": len(located),
        "current": active,
        "read_s": seconds,
    }


def measure(db):
    """Run every stage on the synthetic switches. Returns (observations, where each endpoint is now)."""
    values = {"switches": SWITCHES, "ports": PORTS, "site": SITE, "batches": BATCHES}
    total = SWITCHES * PORTS
    ip = [f"10.255.{n // 256}.{n % 256}" for n in range(SWITCHES)]
    home = {
        ":".join(f"{(0x02 << 40 | n):012x}"[i : i + 2] for i in range(0, 12, 2)): (
            ip[n // PORTS],
            f"Gi1/0/{n % PORTS + 1}",
        )
        for n in range(total)
    }
    empty, position = size(
        db, "empty schema", db.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0]
    )
    first_position = position
    load, _ = write(db, LOAD, **values)
    db.execute("ANALYZE")
    print(f"loaded {SWITCHES} switches, {total} endpoints, read an hour ago, in {load:.1f} s")
    _, position = size(db, "loaded", position)

    write(
        db,
        [
            "INSERT INTO admin (device, action, status, entered) "
            "SELECT ip, 'macsuck', 'queued', LOCALTIMESTAMP - make_interval(mins => round * 10) "
            "FROM device, generate_series(1, %(missed)s) round"
        ],
        missed=MISSED,
    )
    stalled = read_back(db, "stalled", home, 0)
    expect("stalled: queued rows", stalled["queued"], SWITCHES * MISSED)
    expect("stalled: warning", bool(stalled["warning"]), True)
    _, position = size(db, "stalled", position)

    catch_up, reads = 0.0, [stalled["read_s"]]
    for step in range(BATCHES):
        label = f"catch-up {step + 1}/{BATCHES}"
        finish = (
            "UPDATE admin SET status = 'done', started = LOCALTIMESTAMP, finished = LOCALTIMESTAMP "
            "WHERE status = 'queued' "
            "AND (device - '10.255.0.0'::inet) / %(site)s %% %(batches)s = ANY(%(quarters)s)"
        )
        seconds, _ = write(db, (*REREAD, finish), quarters=[step], **values)
        print(f"{label}: stored in {seconds:.2f} s")
        catch_up += seconds
        current = sum(PORTS for n in range(SWITCHES) if n // SITE % BATCHES <= step)
        read = read_back(db, label, home, current)
        reads.append(read["read_s"])
        expect(f"{label}: queued rows", read["queued"], (total - current) // PORTS * MISSED)
    expect("caught up: warning clears", read["warning"], "")
    before, position = size(db, "caught up", position)

    spent, rounds, start = 0.0, 0, position
    for turn in range(ROUNDS):
        first = turn * MOVES
        with db.transaction():
            moved, rows = write(db, [MOVE], first=first, last=first + MOVES - 1)
            reread, _ = write(db, REREAD, quarters=list(range(BATCHES)), **values)
        expect(f"round {turn + 1}: moves", rows, MOVES)
        spent += moved + reread
        rounds += 1
    for mac in islice(home, ROUNDS * MOVES):
        switch, port = home[mac]
        home[mac] = switch, port.replace("Gi1/", "Gi2/")
    last = read_back(db, f"after {ROUNDS} rereads", home, total)
    reads.append(last["read_s"])
    after, _ = size(db, f"after {ROUNDS} rereads", start)
    print(
        f"{ROUNDS} rereads: {spent / ROUNDS:.2f} s of writes each, database grew {(after - before) / 2**20:.1f} MiB, "
        f"{ROUNDS * MOVES} moves kept as history"
    )
    history = db.execute("SELECT count(*) FROM node WHERE NOT active").fetchone()[0]
    expect("history rows", history, ROUNDS * MOVES)
    wal = db.execute(
        "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), %s::pg_lsn)::bigint", (first_position,)
    ).fetchone()[0]
    observed = {
        "switches": last["switches"],
        "endpoints": last["endpoints"],
        "rounds": rounds,
        "stalled": stalled["queued"],
        "remaining": last["queued"],
        "coverage": last["current"] / len(home),
        "synthetic_queue_age_s": stalled["oldest_s"],
        "load_s": round(load, 3),
        "catch_up_s": round(catch_up, 3),
        "round_write_s": round(spent / rounds, 3),
        "read_s": round(max(reads), 3),
        "database_bytes": after,
        "database_growth_bytes": after - before,
        "wal_bytes": wal,
    }
    return observed, home


def postgres(evidence=None):
    """Measure on a throwaway server. `evidence(db, password, address, home)` adds observations before it is removed."""
    import psycopg
    from psycopg import sql

    from lab.recovery_check import _empty_guest

    _empty_guest()
    # PGHOSTADDR and service files can redirect even a connection with an explicit hostname.
    if any(key.startswith("PG") or key == "NETDISCO_DSN" for key in os.environ):
        raise SystemExit(
            "Refusing inherited PostgreSQL or Netdisco settings; use a clean guest environment"
        )
    password, reader = secrets.token_hex(24), secrets.token_hex(24)
    try:
        address = start_database(password)
        with psycopg.connect(
            f"postgresql://netdisco:{password}@{address}/netdisco", autocommit=True, connect_timeout=5
        ) as db:
            db.execute(sql.SQL("CREATE ROLE tracker LOGIN PASSWORD {}").format(sql.Literal(reader)))
            db.execute(GRANTS.read_text())
            os.environ.update(
                NETDISCO_DSN=f"postgresql://tracker:{reader}@{address}/netdisco",
                NETDISCO_TIMEZONE="UTC",
                NETDISCO_MAX_AGE=str(LIMIT),
                NETDISCO_QUIET_AGE="86400",
                NETDISCO_UPLINK_MACS="5",
            )
            observed, home = measure(db)
            if evidence:
                observed |= evidence(db, password, address, home)
    finally:
        for name in (f"{NAME}-schema", f"{NAME}-db"):
            subprocess.run(["docker", "rm", "-fv", name], capture_output=True, timeout=120)
        subprocess.run(["docker", "network", "rm", NAME], capture_output=True, timeout=60)
    _empty_guest()
    return observed


def main():
    if sys.argv[1:] == ["--postgres"]:
        started = time.perf_counter()
        postgres()
        print(
            f"PASS PostgreSQL storage and reads for {SWITCHES} synthetic switches in {time.perf_counter() - started:.0f} s. "
            "Catch-up rows were written by this check: Netdisco polling, queueing and capacity are not measured."
        )
        return
    if sys.argv[1:]:
        raise SystemExit(
            "usage: python -m lab.capacity_check [--postgres]: synthetic only, no live systems"
        )
    started = time.perf_counter()
    names = {
        site: [f"{site}-sw{number}" for number in range(1, size + 1)]
        for site, (size, _) in SITES.items()
    }
    uplinks = {(switches[0], UPLINK) for switches in names.values()}
    home, sightings = {}, []
    for index, (site, switch) in enumerate((s, name) for s, group in names.items() for name in group):
        for port in range(1, PORTS + 1):
            mac = f"02:00:00:00:{index:02x}:{port:02x}"
            home[mac] = switch, f"Gi{port}"
            sighting = {"mac": mac, "switch": switch, "port": f"Gi{port}", "vlan": 110, "seen": SEEN}
            sightings.append(sighting)
            if switch != names[site][0]:  # also in transit on the site's first switch
                sightings.append(sighting | {"switch": names[site][0], "port": UPLINK})
    healthy = dict.fromkeys((switch for group in names.values() for switch in group), HEALTHY)
    switches, total = len(healthy), len(home)

    baseline, changes, seconds = reconcile({}, sightings, healthy, uplinks)
    report("baseline", baseline, switches, total, (switches, total), seconds)
    expect("baseline stores each endpoint once", as_sets(changes), changed(new=set(home)))
    expect("baseline ignores transit ports", {m: p[:2] for m, p in places(baseline).items()}, home)
    expect("baseline coverage", coverage(baseline), (switches, total))
    expect("baseline is not behind", behind(healthy.values(), LIMIT), "")

    for site, (size, alerts) in SITES.items():
        lost = {mac for mac, (switch, _) in home.items() if switch in names[site]}
        unplugged = min(lost)  # really unplugged during the stall; nobody can know before the next poll
        ages = healthy | dict.fromkeys(names[site], STALLED)
        heard = [s for s in sightings if s["switch"] not in names[site]]
        expected = switches - size, total - len(lost)

        stalled, changes, seconds = reconcile(baseline, heard, ages, uplinks)
        report(f"{site} stalled", stalled, switches, total, expected, seconds)
        expect(f"{site}: only its endpoints become unknown", as_sets(changes), changed(stale=lost))
        expect(f"{site}: stalled coverage", coverage(stalled), expected)
        expect(f"{site}: unknown count", count(stalled, endpoints.STALE), len(lost))
        expect(f"{site}: no record or last port is lost", places(stalled), places(baseline))
        message = behind(ages.values(), LIMIT)
        print(f"{site} alert: {message or 'none: too few switches for the Netdisco-behind warning'}")
        expect(f"{site}: Netdisco-behind warning", bool(message), alerts)
        again, changes, _ = reconcile(stalled, heard, ages, uplinks)
        expect(f"{site}: a repeated stalled run changes nothing", as_sets(changes), changed())
        expect(f"{site}: a repeated stalled run keeps records", again, stalled)

        back = [s for s in sightings if s["mac"] != unplugged]
        recovered, changes, seconds = reconcile(stalled, back, healthy, uplinks)
        expected = switches, total - 1
        report(f"{site} recovered", recovered, switches, total, expected, seconds)
        expect(
            f"{site}: recovery confirms all but the unplugged one",
            as_sets(changes),
            changed(changed=lost - {unplugged}, missing={unplugged}),
        )
        expect(f"{site}: recovered coverage", coverage(recovered), expected)
        expect(f"{site}: nothing stays unknown", count(recovered, endpoints.STALE), 0)
        expect(f"{site}: no record or last port is lost", places(recovered), places(baseline))
        expect(f"{site}: warning clears", behind(healthy.values(), LIMIT), "")

    # Keep state across runs: one branch stalls while two endpoints elsewhere exchange ports.
    branch = set(names["synthetic-branch"])
    unavailable = {mac for mac, (switch, _) in home.items() if switch in branch}
    delayed = healthy | dict.fromkeys(branch, STALLED)
    first, second = sightings[:2]
    swapped = [first | {"port": second["port"]}, second | {"port": first["port"]}, *sightings[2:]]
    records = baseline
    cycles = 96
    for cycle in range(cycles):
        stalled_now = cycle % 4 in (0, 1)
        batch = swapped if cycle % 2 == 0 else sightings
        if stalled_now:
            batch = [row for row in batch if row["switch"] not in branch]
        records, changes, _ = reconcile(records, batch, delayed if stalled_now else healthy, uplinks)
        expected_changes = changed(moved={first["mac"], second["mac"]})
        if cycle % 4 == 0:
            expected_changes["stale"] = unavailable
        elif cycle % 4 == 2:
            expected_changes["changed"] = unavailable
        expect(f"cycle {cycle} changes", as_sets(changes), expected_changes)
        expect(f"cycle {cycle} retained identities", records.keys(), baseline.keys())
        expect(
            f"cycle {cycle} stale",
            count(records, endpoints.STALE),
            len(unavailable) if stalled_now else 0,
        )
    expect("full recovery after repeated churn", records, baseline)
    print(
        f"{cycles} consecutive polls: {cycles * 2} moves, {cycles // 4} branch recoveries, {len(records)} records retained"
    )

    print(
        f"PASS {len(SITES)} sites, {switches} synthetic switches, {total} endpoints in "
        f"{time.perf_counter() - started:.2f} s. Measured: in-memory rule time on this machine only. "
        "Not measured: polling, queue, disk, database, backup or traffic capacity."
    )


if __name__ == "__main__":
    main()
