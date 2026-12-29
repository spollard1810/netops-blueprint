"""Exercise setup's real backup and restore on disposable data in an empty lab/vm.sh guest only.

Two phases share nothing but an exchange folder: the encrypted repository, the separately protected escrow and
fixture.json. Here both run in one guest; lab/release_recovery.py runs each in its own.
"""

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LOGIN = "recovery-operator"
RUNNER = (
    "4321:8765"  # synthetic user and group, not root: alone allowed into the root of the runner volume
)


def _run(*args):
    return subprocess.check_output(args, text=True).strip()


def _empty_guest():
    if (
        Path("/var/lib/cloud/data/instance-id").read_text().strip() != "netops-24.04"
        or _run("systemd-detect-virt") != "kvm"
        or any(
            os.environ.get(key)
            for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "COMPOSE_FILE", "COMPOSE_PROJECT_NAME")
        )
        or _run("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
        != "unix:///var/run/docker.sock"
        or _run("docker", "ps", "-aq")
        or _run("docker", "volume", "ls", "-q")
    ):
        raise SystemExit("Use an empty disposable 24.04 lab VM with local Docker")


def guest_id():
    """Tells two guests apart without carrying the machine ID itself."""
    return hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest()


def read_fixture(exchange):
    """The nonsecret description in an exchange folder, after checking that the folder holds nothing else."""
    refused = "Not a protected recovery exchange"
    escrow, description = exchange / "escrow", exchange / "fixture.json"
    private = (
        *(exchange, exchange / "repository", escrow),
        *(escrow / "password", escrow / "login", description),
    )
    try:
        if (
            any(path.is_symlink() or path.stat().st_mode & 0o077 for path in private)
            or sorted(os.listdir(exchange)) != ["escrow", "fixture.json", "repository"]
            or sorted(os.listdir(escrow)) != ["login", "password"]
        ):
            raise SystemExit(refused)
        fixture = json.loads(description.read_text())
    except (OSError, ValueError):
        raise SystemExit(refused) from None
    shapes = {
        "project": r"netops-poc-[0-9a-f]{16}",
        "snapshot": r"[0-9a-f]{64}",
        "origin": r"[0-9a-f]{64}",
    }
    if (
        not isinstance(fixture, dict)
        or fixture.keys() != shapes.keys()
        or not all(re.fullmatch(shape, str(fixture[key])) for key, shape in shapes.items())
    ):
        raise SystemExit(refused)
    return fixture


def isolated(rows, project):
    """Only this project's store and database run, and neither is reachable from outside Docker.

    `rows`: compose project, service, state and ports of every running container, tab separated.
    """
    found = [row.split("\t") for row in rows.splitlines()]
    expected = [[project, service, "running"] for service in ("openbao", "postgres")]
    if sorted(row[:3] for row in found) != expected or any("->" in row[3] for row in found):
        raise SystemExit("Restored services are not isolated")


def _runner(s, upkeep, project, script, user=RUNNER, **kwargs):
    """One shell script on the runner volume, in a throwaway container."""
    return s.run(
        *("docker", "run", "--rm", "-i", "--network", "none", "--user", user, "--entrypoint", "sh"),
        *("-v", f"{project}_runner:/volume", upkeep.RESTIC_IMAGE, "-ec", script),
        **kwargs,
    )


def _logins(s):
    """Every PostgreSQL role signs in over the network with its restored password, and only with it."""
    listed = (s.ROOT / "deploy/compose/postgres/databases").read_text(encoding="utf-8")
    # Loopback is trusted inside the image; the container's own address asks for the password.
    sign_in = 'psql -w -h "$(hostname -i | cut -d " " -f1)" -U "$0" -d "$1" -Atc "SELECT current_user"'
    for line in listed.splitlines():
        if not line.startswith(("database ", "reader ")):
            continue
        kind, role, variable, *extra = line.split()
        database = role if kind == "database" else extra[0].removeprefix("database=")
        for password, expected in ((s.settings.get(variable), role), (secrets.token_hex(36), "")):
            answer = s.inside(
                *("postgres", "sh", "-c", sign_in, role, database),
                env={"PGPASSWORD": password},
                check=False,
            )
            if answer.strip() != expected:
                raise SystemExit(f"Restored database login is wrong: {role}")


def _origin(s, upkeep, exchange, project):
    repository, escrow = str(exchange / "repository"), exchange / "escrow"
    s.FOUNDATION.mkdir(mode=0o700)
    subprocess.run(["sh", s.ROOT / "deploy/compose/generate-env.sh"], cwd=s.FOUNDATION, check=True)
    (s.FOUNDATION / ".env").rename(s.settings.path)
    s.settings.set(COMPOSE_PROJECT_NAME=project, COMPOSE_PROFILES="secrets", BACKUP_FOLDER=repository)
    s.save(escrow / "password", s.settings.get("BACKUP_PASSWORD"))
    s.save(escrow / "login", secrets.token_hex(24))
    upkeep.prepare(repository)
    s.compose("up", "-d", "--wait", "postgres", "openbao")
    s.compose("run", "--rm", "-T", "db-init")
    store = s.Vault()
    store.initialize()
    store.bao("secrets", "enable", "-path=netops", "kv-v2")
    store.add_administrator(LOGIN, (escrow / "login").read_text())
    for db in upkeep.databases():
        s.sql(db, "CREATE TABLE recovery_probe (marker text)")
    label = "com.docker.compose"
    s.run(
        *("docker", "volume", "create", "--label", f"{label}.project={project}"),
        *("--label", f"{label}.volume=runner", f"{project}_runner"),
    )
    _runner(s, upkeep, project, f"chown {RUNNER} /volume; chmod 700 /volume", user="0:0")
    for marker in (project, project + "-later"):
        s.save(s.STATE / "marker", marker)
        _runner(s, upkeep, project, "umask 077; cat > /volume/marker", data=marker)
        s.inside("openbao", "sh", "-ec", "cat > /openbao/logs/marker", data=marker)
        store.put("lab/recovery", marker=marker)
        for db in upkeep.databases():
            s.sql(db, f"DELETE FROM recovery_probe; INSERT INTO recovery_probe VALUES ('{marker}')")
        start = time.monotonic()
        upkeep.backup(upgrade=marker == project)
    elapsed = time.monotonic() - start
    snapshot = json.loads(upkeep.restic("snapshots", "--json", "latest"))[0]["id"]
    # Written last: an interrupted source leaves an exchange that no spare accepts.
    fixture = {"project": project, "snapshot": snapshot, "origin": guest_id()}
    s.save(exchange / "fixture.json", json.dumps(fixture))
    return {
        "snapshot": snapshot,
        "databases": len(upkeep.databases()),
        "elapsed_seconds": round(elapsed, 1),
    }


def _spare(s, upkeep, exchange, fixture):
    project, snapshot = fixture["project"], fixture["snapshot"]
    repository = str(exchange / "repository")
    password = (exchange / "escrow/password").read_text()
    login = (exchange / "escrow/login").read_text()
    try:
        upkeep.restore(repository, secrets.token_hex(32))
    except s.Stopped as error:
        if "another password" not in str(error) or s.settings.path.exists():
            raise
    else:
        raise SystemExit("Wrong recovery password accepted")
    upkeep.restic("check", "--quiet", "--read-data", where=repository, password=password)
    latest = json.loads(
        upkeep.restic("snapshots", "--json", "latest", where=repository, password=password)
    )
    if [row["id"] for row in latest] != [snapshot]:
        raise SystemExit("The latest backup is not the one the source recorded")

    def verify(marker):
        if (s.STATE / "marker").read_text() != marker or s.settings.get(
            "COMPOSE_PROJECT_NAME"
        ) != project:
            raise SystemExit("Restored files do not match")
        if s.inside("openbao", "cat", "/openbao/logs/marker").strip() != marker:
            raise SystemExit("Wrong named volume generation")
        # Intact files are not enough: the job lock is a new directory, made by this user in the volume's root.
        probe = (
            "stat -c %u:%g:%a /volume; cat /volume/marker; echo; "
            "mkdir -m 700 /volume/probe && rmdir /volume/probe && echo writable"
        )
        answer = _runner(s, upkeep, project, probe, check=False)
        if answer.split() != [f"{RUNNER}:700", marker, "writable"]:
            raise SystemExit("Runner volume root or its generation was not restored")
        for db in upkeep.databases():
            if s.sql(db, "SELECT marker FROM recovery_probe") != [[marker]]:
                raise SystemExit(f"Wrong restored generation: {db}")
        if s.Vault().get("lab/recovery") != {"marker": marker}:
            raise SystemExit("Cannot recover the expected secret generation")
        s.Vault.sign_in(LOGIN, login)
        try:
            s.Vault.sign_in(LOGIN, secrets.token_hex(24))
        except s.Stopped:
            pass
        else:
            raise SystemExit("Wrong login password accepted")
        _logins(s)
        columns = (
            '{{.Label "com.docker.compose.project"}}',
            '{{.Label "com.docker.compose.service"}}',
            "{{.State}}",
            "{{.Ports}}",
        )
        isolated(s.run("docker", "ps", "--format", "\t".join(columns)), project)

    def running():
        """setup.sh does it with an installation; here only what `verify` asks."""
        s.compose("up", "-d", "--wait", "postgres", "openbao")

    start = time.monotonic()
    upkeep.restore(repository, password, snapshot)
    running()
    verify(project + "-later")
    elapsed = time.monotonic() - start
    print(
        f"Latest files, volume, {len(upkeep.databases())} databases, logins and OpenBao verified in {elapsed:.1f}s"
    )

    # A rollback looks at the working tree. Keep generated state out of this disposable fixture's history.
    s.run("git", "init", "-q", "-b", "main")
    (s.ROOT / ".gitignore").write_text("state/\n__pycache__/\n")
    s.run("git", "add", ".gitignore", "tools", "deploy", "lab")
    s.run(
        "git",
        "-c",
        "user.name=Lab",
        "-c",
        "user.email=lab@example.invalid",
        "commit",
        "-qm",
        "Synthetic spare",
    )
    # A volume that is left behind would keep this, and what `verify` finds would prove nothing.
    _runner(s, upkeep, project, "chown 0:0 /volume; chmod 755 /volume; touch /volume/left", user="0:0")
    start = time.monotonic()
    # Docker commands inherit fd 0. Supply the fixture's one confirmation only to the Python prompt.
    original = sys.stdin
    try:
        sys.stdin = io.StringIO("yes\n")
        selected = upkeep.choose()
    finally:
        sys.stdin = original
    # Cut off when the data of the newer generation is gone, then once more with what the marker says.
    working = upkeep.compose

    def cut(*args, **more):
        if args[0] == "up":
            raise KeyboardInterrupt
        return working(*args, **more)

    upkeep.compose = cut
    try:
        upkeep.restore(*selected)
    except KeyboardInterrupt:
        pass
    finally:
        upkeep.compose = working
    begun = upkeep.unfinished()
    if [begun.get(key) for key in ("where", "password", "snapshot", "replaces")] != list(selected):
        raise SystemExit("Nothing says how the rollback goes on")
    upkeep.restore(*selected)
    if upkeep.unfinished() or _runner(s, upkeep, project, "ls /volume", user="0:0").split() != [
        "marker"
    ]:
        raise SystemExit("The rollback left something of the newer generation")
    running()
    # A fresh operator cannot reuse an administrator token minted against the newer store.
    s.Vault.issued = ("", 0.0)
    verify(project)
    rollback = time.monotonic() - start
    print(f"Pre-upgrade generation verified after the newer backup in {rollback:.1f}s")
    return {
        "snapshot": snapshot,
        "databases": len(upkeep.databases()),
        "elapsed_seconds": round(elapsed, 1),
        "rollback_seconds": round(rollback, 1),
    }


def _exercise(exchange):
    # Imported in separate interpreters: no shared module paths, cached OpenBao token or setup state.
    from tools.setup import services as s
    from tools.setup import upkeep

    exchange = Path(exchange)
    root = Path.cwd()
    lab = root.parent
    if (
        s.ROOT != root
        or root.name not in {"origin", "spare"}
        or lab.parent != Path("/tmp")
        or not lab.name.startswith("netops-recovery-")
        or (root / ".git").exists()
        or s.STATE.exists()
    ):
        raise SystemExit("Not a fresh recovery fixture")
    if root.name == "origin":
        project = "netops-poc-" + secrets.token_hex(8)
        exchange.mkdir(mode=0o700)
        (exchange / "repository").mkdir(mode=0o700)
    else:
        if (lab / "origin").exists():
            raise SystemExit("Source has not been removed")
        fixture = read_fixture(exchange)
        project = fixture["project"]
    s.STATE.mkdir(mode=0o700)
    try:
        if root.name == "origin":
            result = _origin(s, upkeep, exchange, project)
        else:
            result = _spare(s, upkeep, exchange, fixture)
        s.save(lab / "result.json", json.dumps(result))
    except s.Stopped as error:
        # Only the first line: the rest is raw command output.
        raise SystemExit(f"Recovery {root.name} failed: {str(error).splitlines()[0]}") from None
    finally:
        try:
            if s.settings.path.exists() and s.settings.get("COMPOSE_PROJECT_NAME") == project:
                s.compose("down", "--volumes", "--remove-orphans")
        finally:
            # No service here uses the runner volume, so it is removed by its own name.
            s.run("docker", "volume", "rm", "-f", f"{project}_runner", check=False)
            # Restic writes as root. Hand the repository back, so that it can be moved and removed without sudo.
            s.run(
                *("docker", "run", "--rm", "--network", "none", "--entrypoint", "chown"),
                *("-v", f"{exchange / 'repository'}:/restore", upkeep.RESTIC_IMAGE),
                *("-R", f"{os.getuid()}:{os.getgid()}", "/restore"),
            )


def phase(lab, name, exchange):
    """One phase from a private copy of this checkout, in its own interpreter; returns what it measured."""
    source = Path(__file__).resolve().parents[1]
    root = lab / name
    # The restore function replaces its entire checkout. Only this private copy is expendable.
    for folder in ("tools", "deploy/compose"):
        shutil.copytree(
            source / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__", ".env")
        )
    (root / "lab").mkdir()
    shutil.copyfile(__file__, root / "lab/recovery_check.py")
    code = "import sys; from lab.recovery_check import _exercise; _exercise(sys.argv[1])"
    subprocess.run(
        [sys.executable, "-c", code, str(exchange)],
        cwd=root,
        stdin=subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "HOME": str(lab), "PYTHONNOUSERSITE": "1"},
        check=True,
    )
    shutil.rmtree(root)
    _empty_guest()
    return json.loads((lab / "result.json").read_text())


def main():
    _empty_guest()
    with tempfile.TemporaryDirectory(prefix="netops-recovery-", dir="/tmp") as temp:
        lab = Path(temp)
        for name in ("origin", "spare"):
            phase(lab, name, lab / "exchange")
    print("RECOVERY PASSED")


if __name__ == "__main__":
    main()
