"""Actual stopped-source Postgres/Restic handover, synthetic databases only."""

import hashlib
import json
import os
import secrets
import subprocess
from contextlib import ExitStack
from pathlib import Path

PG = "postgres:18-alpine@sha256:160c9d77c84f677c94b26bd4756374f9e5a482a2d225b727776e4d8ad864bf58"
RESTIC = "restic/restic:0.18.1@sha256:39d9072fb5651c80d75c7a811612eb60b4c06b32ffe87c2e9f3c7222e1797e76"
# Same list as production backups (deploy/compose/postgres/databases).
LIST = Path(__file__).resolve().parents[1] / "deploy/compose/postgres/databases"
DATABASES = tuple(
    fields[1]
    for fields in (line.split() for line in LIST.read_text().splitlines())
    if fields[:1] == ["database"]
)


def docker(*args, data=None, env=None):
    return subprocess.run(
        ["docker", *args], input=data, env=env, stdout=subprocess.PIPE, check=True, timeout=90
    ).stdout


def drill():
    with ExitStack() as stack:
        volume = docker("volume", "create").decode().strip()
        stack.callback(docker, "volume", "rm", volume)
        password = secrets.token_hex(32)

        def restic(*args, data=None):
            return docker(
                "run",
                "--rm",
                "--network=none",
                "-i",
                "-v",
                f"{volume}:/repo",
                "-e",
                "RESTIC_PASSWORD",
                RESTIC,
                "-r",
                "/repo",
                *args,
                data=data,
                env=dict(os.environ, RESTIC_PASSWORD=password),
            )

        def create():
            server = (
                docker(
                    "create",
                    "--network=none",
                    "--memory=512m",
                    "--cpus=1",
                    "-e",
                    "POSTGRES_HOST_AUTH_METHOD=trust",
                    PG,
                )
                .decode()
                .strip()
            )
            stack.callback(docker, "rm", "-f", "-v", server)
            return server

        def pg(server, *args, data=None):
            return docker("exec", "-i", "-u", "postgres", server, *args, data=data)

        def switch(previous, candidate):
            if previous:
                docker("stop", previous)
                if docker("inspect", "--format={{.State.Running}}", previous).strip() != b"false":
                    raise RuntimeError("previous instance still running")
            docker("start", candidate)
            pg(candidate, "sh", "-ec", "until pg_isready -qh 127.0.0.1; do sleep 0.2; done")

        def sql(server, db, statement):
            return pg(server, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", db, "-c", statement)

        def verify(server):
            for db in DATABASES:
                records = sql(server, db, f"SELECT n FROM sentinel WHERE db='{db}' ORDER BY n")
                if records.splitlines() != [str(n).encode() for n in range(1, 14)]:
                    raise RuntimeError("restored sentinel mismatch")

        old, new = create(), create()
        restic("init")
        switch(None, old)
        checksums = {}
        for db in DATABASES:
            pg(old, "createdb", db)
            sql(
                old, db, f"CREATE TABLE sentinel AS SELECT n, '{db}' AS db FROM generate_series(1,13) n"
            )
            dump = pg(old, "pg_dump", "-Fc", "-Z0", db)
            checksums[db] = hashlib.sha256(dump).hexdigest()
            restic(
                "backup",
                "--tag",
                "netops-pg",
                "--tag",
                db,
                "--stdin-filename",
                f"{db}.dump",
                "--stdin",
                data=dump,
            )
        restic("check", "--read-data")
        switch(old, new)
        for db in DATABASES:
            recovered = restic("dump", "--tag", db, "latest", f"/{db}.dump")
            if hashlib.sha256(recovered).hexdigest() != checksums[db]:
                raise RuntimeError("dump checksum mismatch")
            pg(new, "createdb", db)
            pg(new, "pg_restore", "--exit-on-error", "--single-transaction", "-d", db, data=recovered)
        verify(new)
        switch(new, old)
        verify(old)
        return {
            "restored_synthetic_rows": {db: 13 for db in DATABASES},
            "rollback": "verified original database rows",
        }


if __name__ == "__main__":
    print(json.dumps(drill()))
