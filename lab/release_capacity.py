"""Release gate for capacity: `python -m lab.release_capacity`, only in an empty disposable lab/vm.sh 24.04 guest.

Runs the database exercise of lab.capacity_check (1,300 synthetic switches, 62,400 endpoints) with the same guards and
pinned images, then on the same server: measures disk and write-ahead log, dumps the database and restores it beside the
original, and pauses and resumes a real Netdisco backend that reads a few synthetic SNMP agents on the internal network.
It publishes numbers only when every one of them was observed. No switch is polled and no other system is reached, so it
says nothing about how fast Netdisco reads real switches (docs/scale.md, Capacity qualification).
"""

import json
import os
import secrets
import subprocess
import sys
import time
from ipaddress import IPv4Network

from lab import capacity_check as capacity
from lab.recovery_check import _empty_guest
from lab.release_evidence import publish

AGENTS = 4  # synthetic switches the real backend reads
STALL = 30  # seconds the backend stays paused with jobs waiting
DEADLINE = 180  # seconds for the backend to start, or to finish its jobs
# Without each of these, and above zero, there is no evidence to publish.
MEASURED = (
    "synthetic_queue_age_s", "load_s", "catch_up_s", "round_write_s", "read_s", "database_bytes", "wal_bytes",
    "wal_disk_bytes", "data_disk_bytes", "disk_free_bytes", "backup_bytes", "backup_s", "restore_s",
    "restored_read_s", "worker_jobs", "worker_baseline_s", "worker_queue_age_s", "worker_start_lag_s",
    "worker_drain_s",
)  # fmt: skip

# A switch that only answers SNMPv2c get, getnext and getbulk with its system group and one port. Core Perl, so it runs
# in the Netdisco image.
AGENT = r"""
use strict;
use warnings;
use IO::Socket::INET;

my ($name, $community) = @ENV{qw(AGENT_NAME AGENT_COMMUNITY)};

sub tlv {
    my ($tag, $value) = @_;
    my $length = length $value;
    return pack("C2", $tag, $length) . $value if $length < 128;
    return pack("C2 n", $tag, 0x82, $length) . $value;
}
sub integer {
    my ($tag, $number) = @_;
    my $bytes = "\0" . pack("N", $number);
    $bytes = substr($bytes, 1) while length($bytes) > 1 && ord($bytes) == 0 && ord(substr($bytes, 1, 1)) < 128;
    return tlv($tag, $bytes);
}
sub number {
    my $number = 0;
    $number = $number * 256 + $_ for unpack("C*", $_[0]);
    return $number;
}
sub oid {
    my ($first, $second, @rest) = split /\./, $_[0];
    my $value = chr(40 * $first + $second);
    for my $arc (@rest) {
        my @bytes = ($arc & 127);
        unshift @bytes, ($arc >> 7 * @bytes & 127) | 128 while $arc >> 7 * @bytes;
        $value .= pack("C*", @bytes);
    }
    return tlv(6, $value);
}
sub arcs {
    my ($first, @bytes) = unpack("C*", $_[0]);
    my @arcs = (int($first / 40), $first % 40);
    my $arc = 0;
    for (@bytes) {
        $arc = ($arc << 7) | ($_ & 127);
        next if $_ & 128;
        push @arcs, $arc;
        $arc = 0;
    }
    return join ".", @arcs;
}
# The next element of $$buffer as (tag, value), removed from it.
sub take {
    my ($buffer) = @_;
    my ($tag, $length) = unpack("C2", substr($$buffer, 0, 2, ""));
    $length = number(substr($$buffer, 0, $length & 127, "")) if $length & 128;
    return ($tag, substr($$buffer, 0, $length, ""));
}
sub key { return pack("N*", split /\./, $_[0]) }

my %mib = (
    "1.3.6.1.2.1.1.1.0" => tlv(4, "Synthetic lab switch"),
    "1.3.6.1.2.1.1.2.0" => oid("1.3.6.1.4.1.99999.1"),
    "1.3.6.1.2.1.1.3.0" => integer(0x43, 360000),
    "1.3.6.1.2.1.1.4.0" => tlv(4, "synthetic"),
    "1.3.6.1.2.1.1.5.0" => tlv(4, $name),
    "1.3.6.1.2.1.1.6.0" => tlv(4, "synthetic"),
    "1.3.6.1.2.1.1.7.0" => integer(2, 2),
    "1.3.6.1.2.1.2.1.0" => integer(2, 1),
    "1.3.6.1.2.1.2.2.1.1.1" => integer(2, 1),
    "1.3.6.1.2.1.2.2.1.2.1" => tlv(4, "Gi1/0/1"),
    "1.3.6.1.2.1.2.2.1.3.1" => integer(2, 6),
    "1.3.6.1.2.1.2.2.1.7.1" => integer(2, 1),
    "1.3.6.1.2.1.2.2.1.8.1" => integer(2, 1),
    "1.3.6.1.2.1.31.1.1.1.1.1" => tlv(4, "Gi1/0/1"),
);
my @order = sort { key($a) cmp key($b) } keys %mib;

# (name, binding) of what follows $asked; at the end, $asked itself with endOfMibView.
sub successor {
    my ($asked) = @_;
    my ($found) = grep { key($_) gt key($asked) } @order;
    return ($asked, tlv(0x30, oid($asked) . tlv(0x82, ""))) unless defined $found;
    return ($found, tlv(0x30, oid($found) . $mib{$found}));
}

my $socket = IO::Socket::INET->new(LocalPort => 161, Proto => "udp") or die "bind: $!";
while (defined $socket->recv(my $packet, 65535)) {
    my (undef, $message) = take(\$packet);
    my (undef, $version) = take(\$message);
    my (undef, $secret) = take(\$message);
    next unless number($version) == 1 && $secret eq $community;
    my ($kind, $pdu) = take(\$message);
    my (undef, $id) = take(\$pdu);
    my (undef, $once) = take(\$pdu);
    my (undef, $repeat) = take(\$pdu);
    my (undef, $list) = take(\$pdu);
    my @asked;
    while (length $list) {
        my (undef, $binding) = take(\$list);
        my (undef, $asked) = take(\$binding);
        push @asked, arcs($asked);
    }
    my @reply;
    if ($kind == 0xA0) {
        @reply = map { tlv(0x30, oid($_) . ($mib{$_} // tlv(0x80, ""))) } @asked;
    } elsif ($kind == 0xA1) {
        @reply = map { (successor($_))[1] } @asked;
    } elsif ($kind == 0xA5) {
        @reply = map { (successor($_))[1] } splice(@asked, 0, number($once));
        for (1 .. number($repeat)) {
            for (@asked) {
                my ($found, $binding) = successor($_);
                push @reply, $binding;
                $_ = $found;
            }
        }
    } else {
        next;
    }
    my $body = tlv(2, $id) . integer(2, 0) . integer(2, 0) . tlv(0x30, join("", @reply));
    $socket->send(tlv(0x30, integer(2, 1) . tlv(4, $community) . tlv(0xA2, $body)));
}
"""


def disk(db):
    """What the database takes on the guest's disk now, and what is left."""
    container, data = f"{capacity.NAME}-db", "/var/lib/postgresql"
    used = capacity.docker("exec", container, "du", "-sk", data).split()[0]
    free = capacity.docker("exec", container, "df", "-Pk", data).splitlines()[-1].split()[3]
    wal = db.execute("SELECT sum(size)::bigint FROM pg_ls_waldir()").fetchone()[0]
    return {
        "wal_disk_bytes": wal,
        "data_disk_bytes": int(used) * 1024,
        "disk_free_bytes": int(free) * 1024,
    }


def backup_restore(db, password, address, home):
    """Dump as tools.setup.upkeep.backup does, restore into an empty database, and read the copy as production does."""
    import psycopg

    container, dump = f"{capacity.NAME}-db", "/tmp/netdisco.dump"
    started = time.perf_counter()
    capacity.docker(
        "exec", container, "pg_dump", "-U", "netdisco", "-Fc", "-Z0", "-f", dump, "netdisco"
    )
    backup = time.perf_counter() - started
    size = int(capacity.docker("exec", container, "stat", "-c", "%s", dump))
    capacity.docker("exec", container, "createdb", "-U", "netdisco", "restored")
    started = time.perf_counter()
    capacity.docker(
        "exec", container, "pg_restore", "-U", "netdisco", "--exit-on-error", "-d", "restored", dump
    )
    restore = time.perf_counter() - started
    with psycopg.connect(
        f"postgresql://netdisco:{password}@{address}/restored", autocommit=True, connect_timeout=5
    ) as copy:
        for table in capacity.TABLES:
            query = f"SELECT count(*), sum(hashtextextended(t::text, 0)) FROM {table} t"
            capacity.expect(
                f"restored {table}", copy.execute(query).fetchone(), db.execute(query).fetchone()
            )
        os.environ["NETDISCO_DSN"] = os.environ["NETDISCO_DSN"].rsplit("/", 1)[0] + "/restored"
        read = capacity.read_back(copy, "restored", home, len(home))
    print(
        f"backup {size / 2**20:.1f} MiB in {backup:.1f} s, restored in {restore:.1f} s with identical rows"
    )
    return {
        "backup_bytes": size,
        "backup_s": round(backup, 3),
        "restore_s": round(restore, 3),
        "restored_switches": read["switches"],
        "restored_endpoints": read["endpoints"],
        "restored_read_s": round(read["read_s"], 3),
    }


def statuses(db, jobs):
    return dict(
        db.execute(
            "SELECT status, count(*) FROM admin WHERE job = ANY(%s) GROUP BY status", (jobs,)
        ).fetchall()
    )


def queue(db, devices):
    """One `discover` job per device, as Netdisco's web page queues it. Returns the job numbers."""
    rows = db.execute(
        "INSERT INTO admin (device, action, status, entered) "
        "SELECT device::inet, 'discover', 'queued', LOCALTIMESTAMP FROM unnest(%s::text[]) device RETURNING job",
        (list(devices),),
    ).fetchall()
    return [job for (job,) in rows]


def drained(db, jobs):
    """Wait until the backend has finished every job; returns the seconds it took."""
    started = time.monotonic()
    while (found := statuses(db, jobs)) != {"done": len(jobs)}:
        if time.monotonic() - started > DEADLINE:
            raise SystemExit(f"FAIL Netdisco jobs not done in {DEADLINE} s: {found}")
        time.sleep(0.2)
    return time.monotonic() - started


def discovered(db):
    """{address: (name, last discovery)} of what Netdisco has stored."""
    rows = db.execute("SELECT host(ip), name, last_discover FROM device").fetchall()
    return {address: (name, seen) for address, name, seen in rows}


def stall_and_resume(db, backend, agents):
    """Jobs wait while the real backend is paused, and it finishes all of them once it runs again."""
    started = time.monotonic()
    while subprocess.run(
        ["docker", "exec", backend, "pgrep", "-f", "nd2: master"], capture_output=True, timeout=10
    ).returncode:
        if time.monotonic() - started > DEADLINE:
            raise SystemExit("FAIL Netdisco backend did not start")
        time.sleep(1)

    baseline = drained(db, queue(db, agents))
    capacity.docker("pause", backend)
    before = discovered(db)
    capacity.expect(
        "discovered synthetic switches", {ip: name for ip, (name, _) in before.items()}, agents
    )
    jobs = queue(db, agents)
    time.sleep(STALL)
    capacity.expect("paused: every job waits", statuses(db, jobs), {"queued": len(jobs)})
    age = float(
        db.execute(
            "SELECT extract(epoch FROM LOCALTIMESTAMP - min(entered)) FROM admin WHERE job = ANY(%s)",
            (jobs,),
        ).fetchone()[0]
    )
    capacity.expect("paused: nothing is read", discovered(db), before)
    # Netdisco writes job times to the second.
    resumed = db.execute("SELECT date_trunc('second', LOCALTIMESTAMP)").fetchone()[0]
    capacity.docker("unpause", backend)
    drain = drained(db, jobs)

    count, lag = db.execute(
        "SELECT count(*), extract(epoch FROM max(started - entered)) FROM admin "
        "WHERE job = ANY(%s) AND started >= %s",
        (jobs, resumed),
    ).fetchone()
    capacity.expect("resumed: jobs started after the pause", count, len(jobs))
    after = discovered(db)
    capacity.expect(
        "resumed: every synthetic switch read again",
        {ip: name for ip, (name, seen) in after.items() if seen >= resumed},
        agents,
    )
    print(
        f"Netdisco backend: {len(jobs)} jobs waited {age:.1f} s while paused, all done {drain:.1f} s after resume"
    )
    return {
        "worker_jobs": len(jobs),
        "worker_baseline_s": round(baseline, 3),
        "worker_queue_age_s": round(age, 3),
        "worker_start_lag_s": round(float(lag), 3),
        "worker_drain_s": round(drain, 3),
        "worker_remaining": statuses(db, jobs).get("queued", 0),
    }


def collector(db, password, address):
    """The pinned Netdisco backend with the shipped settings, on a database of its own, reading synthetic agents."""
    import psycopg

    netdisco = capacity.image("netdisco.yaml", "x-nd-backend-image")
    community = secrets.token_hex(16)
    backend = f"{capacity.NAME}-backend"
    containers = []
    db.execute("CREATE DATABASE collector")
    capacity.deploy_schema(password, "collector")
    try:
        agents = {}
        for number in range(1, AGENTS + 1):
            container, name = f"{capacity.NAME}-agent{number}", f"collector-{number}"
            containers.append(container)
            capacity.docker(
                "run", "-d", "--pull", "never", "--name", container, "--network", capacity.NAME,
                "--memory", "64m", "--user", "0", "-e", "AGENT_NAME", "-e", "AGENT_COMMUNITY",
                "--entrypoint", "perl", netdisco, "-e", AGENT,
                env={"AGENT_NAME": name, "AGENT_COMMUNITY": community},
            )  # fmt: skip
            agents[capacity.address_of(container)] = name
        subnet = IPv4Network(
            capacity.docker(
                "network", "inspect", "-f", "{{(index .IPAM.Config 0).Subnet}}", capacity.NAME
            )
        )
        # deployment.yml refuses every address; a site opens its own networks this way (tools.setup.services).
        scope = json.dumps({"discover_only": [str(subnet)], "discover_no": []})
        containers.append(backend)
        capacity.docker(
            "run", "-d", "--pull", "never", "--name", backend, "--network", capacity.NAME, "--init",
            "--memory", "2560m", "--cpus", "2.0",
            "-v", f"{capacity.SERVICES.parent / 'netdisco'}:/home/netdisco/environments:ro",
            "-e", "NETDISCO_DB_HOST=db", "-e", "NETDISCO_DB_NAME=collector", "-e", "NETDISCO_DB_PORT=5432",
            "-e", "NETDISCO_DB_USER=netdisco", "-e", "NETDISCO_DB_PASS", "-e", "NETDISCO_CURRENT_PG_VERSION=18",
            "-e", "DEPLOY_ADMIN_USER=NO", "-e", "NETDISCO_RO_COMMUNITY", "-e", "NETDISCO_WITH_CONFIGURATION",
            netdisco,
            env={
                "NETDISCO_DB_PASS": password,
                "NETDISCO_RO_COMMUNITY": community,
                "NETDISCO_WITH_CONFIGURATION": scope,
            },
        )  # fmt: skip
        with psycopg.connect(
            f"postgresql://netdisco:{password}@{address}/collector", autocommit=True, connect_timeout=5
        ) as jobs:
            return stall_and_resume(jobs, backend, agents)
    finally:
        for container in containers:
            subprocess.run(["docker", "rm", "-fv", container], capture_output=True, timeout=120)


def evidence(db, password, address, home):
    return disk(db) | backup_restore(db, password, address, home) | collector(db, password, address)


def require(observed):
    """Stop unless every observation is there and shows the full size, recovery, and a restored copy."""
    capacity.expect("missing observations", [k for k in MEASURED if not (observed.get(k) or 0) > 0], [])
    wanted = {
        "switches": 1300,
        "endpoints": 62400,
        "rounds": 36,
        "stalled": 7800,
        "remaining": 0,
        "coverage": 1.0,
        "restored_switches": 1300,
        "restored_endpoints": 62400,
        "worker_remaining": 0,
    }
    for key, value in wanted.items():
        capacity.expect(key, observed.get(key), value)
    capacity.expect(
        "jobs waited through the whole pause", observed["worker_queue_age_s"] >= STALL, True
    )


def main():
    if sys.argv[1:]:
        raise SystemExit("usage: python -m lab.release_capacity: synthetic only, no live systems")
    _empty_guest()
    for pinned in (
        capacity.image("postgres.yaml", "x-pg-image"),
        capacity.image("netdisco.yaml", "x-nd-backend-image"),
    ):
        if subprocess.run(
            ["docker", "image", "inspect", pinned], capture_output=True, timeout=60
        ).returncode:
            capacity.docker("pull", "-q", pinned)
    observed = capacity.postgres(evidence)
    require(observed)
    print(json.dumps(observed, separators=(",", ":")))
    publish(observed)
    print("RELEASE CAPACITY PASSED")


if __name__ == "__main__":
    main()
