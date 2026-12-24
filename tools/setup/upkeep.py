"""What keeps an installation going without anyone: `sh setup.sh upkeep`, started every 15 minutes by systemd.

Every run restarts services that hang and reports to the health page, which alerts people (deploy/compose/gatus.yaml).
Once a night it also makes a backup, renews the jobs' OpenBao logins when they are a month old, and removes what
upgrades left behind. `restore` turns an empty server into the backed-up one.
"""

import json
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import requests

from tools.access import PROJECTS

from . import services
from .address import expiring
from .services import (
    ROOT,
    STATE,
    Jobs,
    Stopped,
    Vault,
    compose,
    inside,
    run,
    save,
    script,
    settings,
    sql,
)

RESTIC_IMAGE = (
    "restic/restic:0.20.0@sha256:93999df80d4ac6cb148e82d2ef1fe6a81996f17ff535e772723538211b31555a"
)
NOTES = STATE / "upkeep.json"
STAGE = STATE / "backup-stage"
LOCAL = STATE / "backups"
PREVIOUS = STATE / "previous"  # in a backup made for an upgrade: the commit that ran before it
# Databases are dumped and OpenBao makes its own snapshot; these volumes are copied as they are. The rest is rebuilt.
VOLUMES = ("git", "media", "caddy-data", "runner", "oxidized-keys", "openbao-audit", "flows")
NOT_KEPT = ("venv", "python", "bin", "backups", "restore")
NIGHT = 2  # o'clock, server time
RENEW_DAYS, VALID = 30, "2160h"


@contextmanager
def alone(wait=False):
    """Only one of installation, restore and upkeep at a time. Yields False when another one is running."""
    import fcntl

    STATE.mkdir(exist_ok=True)
    with open(STATE / "upkeep.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


# --- backup ----------------------------------------------------------------------------------------------------------


def databases():
    listed = (ROOT / "deploy/compose/postgres/databases").read_text(encoding="utf-8").splitlines()
    return [line.split()[1] for line in listed if line.startswith("database ")]


def folder():
    return settings.get("BACKUP_FOLDER") or str(LOCAL)


def restic(*args, where=None, password=None, mounts=(), **kwargs):
    """Restic in its container, which may read files of every owner; the folder is the repository."""
    command = (
        *("docker", "run", "--rm", "--network", "none", "--hostname", "netops"),
        *("-e", "RESTIC_PASSWORD", "-e", "RESTIC_REPOSITORY=/backups"),
        *("-v", f"{where or folder()}:/backups"),
        *(part for mount in mounts for part in ("-v", mount)),
        *(RESTIC_IMAGE, "--no-cache", *args),
    )
    env = {"RESTIC_PASSWORD": password or settings.get("BACKUP_PASSWORD")}
    try:
        return run(*command, env=env, timeout=6 * 3600, **kwargs)
    except Stopped as problem:
        if "wrong password" in str(problem):
            raise Stopped(f"The backups in {where or folder()} have another password") from None
        raise


def prepare(where):
    """Make `where` a backup folder, or check that this installation's password opens the one it is."""
    if (Path(where) / "config").exists():
        restic("cat", "config", where=where)
    else:
        restic("init", where=where)


def _volumes(project):
    present = run("docker", "volume", "ls", "-q").split()
    return [name for name in VOLUMES if f"{project}_{name}" in present]


def backup():
    where, project = folder(), settings.get("COMPOSE_PROJECT_NAME")
    if where == str(LOCAL) and not LOCAL.exists():
        LOCAL.mkdir(mode=0o700)
        prepare(where)
    if not os.path.exists(os.path.join(where, "config")):
        # Never start a new one here: an unmounted share looks exactly like this.
        raise Stopped(f"The backup folder {where} is not there. Is the share mounted?")
    shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir(mode=0o700)
    try:
        for name in databases():
            compose(
                *("exec", "-T", "postgres", "pg_dump", "-U", "postgres", "-Fc", "-Z0", name),
                output=STAGE / f"{name}.dump",
            )
        inside(
            *("openbao", "sh", "-c"),
            "bao operator raft snapshot save /tmp/snapshot >&2 && cat /tmp/snapshot; r=$?; rm -f /tmp/snapshot; exit $r",
            env={"BAO_TOKEN": Vault().token()},
            output=STAGE / "openbao.snapshot",
        )
        volumes = _volumes(project)
        (STAGE / "volumes").write_text("\n".join(volumes) + "\n")
        restic("unlock")  # of a run that was cut off; never a lock in use
        restic(
            *("backup", "--quiet", "/backup"),
            *(part for name in NOT_KEPT for part in ("--exclude", f"/backup/files/state/{name}")),
            mounts=[
                f"{ROOT}:/backup/files:ro",
                *(f"{project}_{name}:/backup/volumes/{name}:ro" for name in volumes),
            ],
        )
    finally:
        shutil.rmtree(STAGE, ignore_errors=True)
    restic(
        *("forget", "--quiet", "--prune"),
        *("--keep-daily", "14", "--keep-weekly", "8", "--keep-monthly", "12"),
    )
    restic("check", "--quiet")


def vacate():
    """Remove this installation, so that its last backup can be restored here. Returns the folder and password of it."""
    where, password, project = (
        folder(),
        settings.get("BACKUP_PASSWORD"),
        settings.get("COMPOSE_PROJECT_NAME"),
    )
    found = json.loads(restic("snapshots", "--json", "latest"))
    if not found:
        raise Stopped(f"There is no backup in {where}")
    print(
        f"This installation is replaced by the backup of {found[0]['time'][:16].replace('T', ' ')} UTC."
    )
    print(
        "Everything that happened after it is lost: changes in NetBox and Git, and the history of what was seen."
    )
    if input("Type yes to go on: ").strip().lower() != "yes":
        raise Stopped("Nothing was changed")
    compose("down", "--remove-orphans")
    volumes = run(
        "docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"
    )
    if volumes.split():
        run("docker", "volume", "rm", *volumes.split())
    for old in STATE.iterdir():
        if old.name not in (*NOT_KEPT, "upkeep.lock", "setup.log"):
            shutil.rmtree(old) if old.is_dir() else old.unlink()
    git = ("git", "-c", "user.name=NetOps setup", "-c", "user.email=setup@netops.internal")
    if run(*git, "status", "--porcelain"):
        run(*git, "stash", "push", "--include-untracked", "-m", "before the rollback")
    return where, password


def restore(where, password):
    """This empty server becomes the backed-up one, with the version it ran. The old server must stay off."""
    if settings.path.exists():
        raise Stopped("There is an installation here already. Restore onto an empty server.")
    if (ROOT / ".git").exists() and run("git", "status", "--porcelain"):
        raise Stopped("This folder has changes; use a fresh copy of the repository.")
    where = os.path.abspath(where)
    if not os.path.exists(os.path.join(where, "config")):
        raise Stopped(f"{where} is not a backup folder")
    found = json.loads(restic("snapshots", "--json", "latest", where=where, password=password))
    print(f"Restoring the backup of {found[0]['time'][:16].replace('T', ' ')}", flush=True)
    target = STATE / "restore"
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(mode=0o700)

    def fetch(path, mount):
        restic(
            *("restore", "--quiet", f"latest:{path}", "--target", "/restore"),
            where=where,
            password=password,
            mounts=[f"{mount}:/restore"],
        )

    fetch("/backup/files", target)
    # They belonged to the user of the old server.
    owner = f"{os.getuid()}:{os.getgid()}"
    run(
        *("docker", "run", "--rm", "--network", "none", "--entrypoint", "chown"),
        *("-v", f"{target}:/restore", RESTIC_IMAGE, "-R", owner, "/restore"),
    )
    for old in ROOT.iterdir():
        if old != STATE:
            shutil.rmtree(old) if old.is_dir() and not old.is_symlink() else old.unlink()
    for new in target.iterdir():
        if new.name != "state":
            shutil.move(new, ROOT / new.name)
    for new in (target / "state").iterdir():
        if not (STATE / new.name).exists():
            shutil.move(new, STATE / new.name)
    shutil.rmtree(target)
    if PREVIOUS.exists():
        run("git", "reset", "-q", "--hard", PREVIOUS.read_text().strip())
        run("git", "clean", "-q", "-fd")  # what an unpacked new version brought
        PREVIOUS.unlink()
    settings.set(
        BACKUP_FOLDER=where,
        EDGE_LAN_ADDRESS=os.environ.get("EDGE_LAN_ADDRESS", ""),
        EDGE_TAILNET_ADDRESS="",
    )
    (services.FOUNDATION / "initialized").unlink(missing_ok=True)

    project = settings.get("COMPOSE_PROJECT_NAME")
    for name in (STAGE / "volumes").read_text().split():
        label = "com.docker.compose"
        run(
            *("docker", "volume", "create", "--label", f"{label}.project={project}"),
            *("--label", f"{label}.volume={name}", f"{project}_{name}"),
        )
        fetch(f"/backup/volumes/{name}", f"{project}_{name}")
    print("Files are back; loading the databases", flush=True)
    compose("up", "-d", "--wait", "postgres")
    compose("run", "--rm", "-T", "db-init")
    for name in databases():
        with open(STAGE / f"{name}.dump", "rb") as dump:
            compose(
                *("exec", "-T", "postgres", "pg_restore", "-U", "postgres", "-d", name),
                *("--clean", "--if-exists", "--exit-on-error"),
                source=dump,
            )
    print("Loading the secrets store", flush=True)
    _restore_store()
    shutil.rmtree(STAGE)


def _restore_store():
    """OpenBao only loads a snapshot into a running store: a throwaway one, which the snapshot then replaces."""
    compose("up", "-d", "--wait", "openbao")
    made = json.loads(
        inside(
            *("openbao", "bao", "operator", "init", "-recovery-shares=1"),
            *("-recovery-threshold=1", "-format=json"),
        )
    )
    store = Vault()
    store.ready()
    with open(STAGE / "openbao.snapshot", "rb") as snapshot:
        inside(
            *("openbao", "sh", "-c"),
            "cat > /tmp/snapshot && bao operator raft snapshot restore -force /tmp/snapshot; r=$?; rm -f /tmp/snapshot; exit $r",
            env={"BAO_TOKEN": made["root_token"]},
            source=snapshot,
        )
    compose("restart", "openbao")
    store.ready()


# --- the rest of the night -------------------------------------------------------------------------------------------


def renew():
    """New OpenBao logins for the jobs. The old ones stay valid, for jobs already running, until they expire."""
    store, semaphore = Vault(), Jobs()
    for role, project in PROJECTS.items():
        base = f"auth/approle/role/netops-{role}"
        role_id = store.bao("read", "-field=role_id", f"{base}/role-id").strip()
        secret = store.bao("write", "-field=secret_id", f"{base}/secret-id", f"ttl={VALID}").strip()
        login = json.dumps({"role_id": role_id, "secret_id": secret})
        store.bao(
            "write", "-field=token", "auth/approle/login", "-", data=login
        )  # works, or stops here
        semaphore.set_secret(project, secret)


# Logins of other systems, which nobody here can renew: where each is changed (docs/server.md, Change a login).
BORROWED = {
    "solarwinds/read": "SolarWinds",
    "ion/read": "Palo Alto SD-WAN",
    "meraki/read": "Meraki",
    "cloudvision/read": "CloudVision",
    "devices/read": "read-only switch login",
    "devices/write": "switch login for pushes",
}


def aged(stored, limit, now):
    """What to say about logins older than `limit` days. `stored`: {name: ISO time, or "" when there is none}."""
    old = []
    for name, when in stored.items():
        # OpenBao writes nanoseconds.
        days = (now - datetime.fromisoformat(when[:19] + "+00:00")).days if when else 0
        if limit and days > limit:
            old.append(f"{name} ({days} days)")
    return f"change these logins, docs/server.md#change-a-login: {', '.join(old)}" if old else ""


def ages():
    store = Vault()
    limit = int(settings.get("LOGIN_MAX_DAYS") or 365)
    return aged(
        {name: store.stored_at(path) for path, name in BORROWED.items()}, limit, datetime.now(UTC)
    )


def cleanup():
    """Images and build leftovers of earlier versions, and audit logs older than a year."""
    size = inside("openbao", "stat", "-c", "%s", "/openbao/logs/audit.log")
    if int(size) > 50_000_000:
        script("openbao.sh", "audit-rotate")
    inside("openbao", "find", "/openbao/logs", "-name", "audit-*.log", "-mtime", "+365", "-delete")
    project = settings.get("COMPOSE_PROJECT_NAME")
    names = run("docker", "ps", "-a", "--format", "{{.Names}}").split()
    if any(not name.startswith(project) for name in names):
        return  # a shared Docker: what lies around there may belong to someone else
    run("docker", "builder", "prune", "--force", "--filter", "until=168h")
    run("docker", "image", "prune", "--force", "--filter", "until=168h")
    used = {line.split("@")[-1]: line.split(":")[0] for line in compose("config", "--images").split()}
    listed = run(
        "docker", "image", "ls", "--digests", "--format", "{{.Repository}} {{.Digest}} {{.ID}}"
    )
    for line in listed.splitlines():
        repository, digest, _ = line.split()
        if repository in used.values() and digest != "<none>" and digest not in used:
            run("docker", "image", "rm", f"{repository}@{digest}", check=False)


# --- what people should know -----------------------------------------------------------------------------------------


def down(expected, rows):
    """{service: its state} for what should run and does not. `rows`: "service state health" of every container."""
    found = {}
    for row in rows:
        name, state, *health = row.split()
        found[name] = "hanging" if [state, *health] == ["running", "unhealthy"] else state
    return {
        name: found.get(name, "missing") for name in sorted(expected) if found.get(name) != "running"
    }


def heal(patience=180):
    """Restart services that run but stopped answering, and say what is still not running afterwards."""
    listed = json.loads(compose("config", "--format", "json"))["services"]
    expected = {name for name, service in listed.items() if service.get("restart") == "unless-stopped"}

    def look():
        return down(
            expected,
            compose("ps", "-a", "--format", "{{.Service}} {{.State}} {{.Health}}").splitlines(),
        )

    problems = look()
    if hanging := [name for name, state in problems.items() if state == "hanging"]:
        print("restarting", *hanging, flush=True)
        compose("restart", *hanging)
        deadline = time.monotonic() + patience
        # A service that was just started is "running starting" until it answers.
        while (rows := compose("ps", "--format", "{{.Service}} {{.Health}}").split("\n")) and any(
            row.split()[:1] and row.split()[0] in hanging and row.split()[1:] == ["starting"]
            for row in rows
        ):
            if time.monotonic() > deadline:
                return f"did not come back after a restart: {', '.join(hanging)}"
            time.sleep(5)
        problems = look()
    return ", ".join(f"{name} is {state}" for name, state in problems.items())


def disk():
    # Databases, Git and the audit log are where Docker keeps its data, which may be another disk.
    docker = run("docker", "info", "--format", "{{.DockerRootDir}}").strip()
    for path in dict.fromkeys([str(ROOT), folder(), docker]):
        if os.path.exists(path):
            space = shutil.disk_usage(path)
            if space.free < max(10 * 2**30, space.total // 20):
                return f"only {space.free // 2**30} GB free at {path}"
    return ""


def failing_jobs(tasks, scheduled):
    """Names of scheduled jobs whose last two runs both failed. `tasks`: newest first, as Semaphore lists them.

    Whoever starts a job by hand sees its result; only what runs by itself needs an alert.
    """
    runs = {}
    for task in tasks:
        if task["template_id"] in scheduled and task["status"] in ("success", "error"):
            runs.setdefault(task["tpl_alias"], []).append(task["status"])
    return sorted(name for name, last in runs.items() if last[:2] == ["error", "error"])


def stuck(tasks, now):
    """Names of jobs that have been waiting to start for an hour: nothing runs them."""
    old = (now - timedelta(hours=1)).astimezone(UTC)
    return sorted(
        {
            task["tpl_alias"]
            for task in tasks
            if task["status"] in ("waiting", "starting")
            and datetime.fromisoformat(task["created"]) < old
        }
    )


def jobs():
    semaphore = Jobs()
    names, waiting = [], []
    for project in semaphore.http.call("GET", "/projects"):
        base = f"/project/{project['id']}"
        schedules = semaphore.http.call("GET", base + "/schedules") or []
        tasks = semaphore.http.call("GET", base + "/tasks/last?limit=200") or []
        names += failing_jobs(tasks, {row["template_id"] for row in schedules if row["active"]})
        waiting += stuck(tasks, datetime.now(UTC))
    problems = [f"failed twice in a row: {', '.join(names)}"] if names else []
    if waiting:
        problems.append(f"waiting for over an hour, nothing runs them: {', '.join(waiting)}")
    return "; ".join(problems)


def behind(ages, limit):
    """What to say when Netdisco cannot keep up. `ages`: seconds since each switch was last read. A few old ones are
    switches that do not answer, which SolarWinds reports; many at once are ours."""
    late = [age for age in ages if age > limit]
    if len(late) < 3 or len(late) * 10 < len(ages):
        return ""
    return (
        f"{len(late)} of {len(ages)} switches were not read for {limit // 60} minutes: Netdisco has more to do than time, "
        "or no way to them (docs/scale.md, Polling)"
    )


def polling():
    if "netdisco" not in settings.get("COMPOSE_PROFILES").split(","):
        return ""
    query = "SELECT extract(epoch FROM now() - last_macsuck)::bigint FROM device WHERE last_macsuck IS NOT NULL"
    ages = [int(row[0]) for row in sql("netdisco", query) if row[0]]
    return behind(ages, int(settings.get("NETDISCO_MAX_AGE") or 2400))


def unsaved(listed, saved, since, now, patience=timedelta(hours=26)):
    """Switches without a new configuration for over a day. `saved`: {name: when it was last archived}; `since`: {name:
    when it was first found missing}, kept between runs because a restart of Oxidized forgets `saved`."""
    missing = {name for name in listed if name not in saved or now - saved[name] > patience}
    for name in set(since) - missing:
        del since[name]
    for name in missing:
        since.setdefault(name, now.isoformat(timespec="seconds"))
    old = sorted(name for name in missing if now - datetime.fromisoformat(since[name]) > patience)
    if not old:
        return ""
    more = f" and {len(old) - 8} more" if len(old) > 8 else ""
    return (
        f"no configuration for over a day: {', '.join(old[:8])}{more}. Why: docker compose logs oxidized "
        "(login refused, another hostname, not reachable)"
    )


def configurations(notes, now):
    if "oxidized" not in settings.get("COMPOSE_PROFILES").split(","):
        return ""
    look = (
        "cut -d, -f1 /run/oxidized/home/router.db; echo; "
        'cd /var/lib/oxidized/archive-state && for f in *.json; do [ ! -e "$f" ] || jq -c --arg n "${f%.json}" '
        "'[$n, .archived]' \"$f\"; done"
    )
    if refused := inside(
        "oxidized", "sh", "-c", "cat /run/oxidized/home/login-refused 2>/dev/null", check=False
    ):
        return (
            f"backups have stopped: {refused.strip()} refused the switch login. One switch is tried every hour, so that the "
            "account is not locked. Enter the right password: sh setup.sh onboard, step 6"
        )
    listed, _, saved = inside("oxidized", "sh", "-c", look).partition("\n\n")
    rows = (json.loads(line) for line in saved.splitlines() if line)
    times = {name: datetime.fromisoformat(when) for name, when in rows}
    return unsaved(set(listed.split()), times, notes.setdefault("unsaved", {}), now)


def report(name, problem):
    reply = requests.post(  # setup.sh keeps 127.0.0.1 out of any proxy
        f"http://127.0.0.1:8083/api/v1/endpoints/upkeep_{name}/external",
        params={"success": str(not problem).lower(), "error": problem[:300]},
        headers={"Authorization": "Bearer " + settings.get("HEALTH_TOKEN")},
        timeout=20,
    )
    if not reply.ok:
        raise Stopped(f"the health page refused the report {name}: {reply.text[:200]}")


def attempt(task):
    """What is wrong, or ""; never an exception, so that one problem does not hide the others."""
    try:
        return task() or ""
    except (Stopped, OSError, ValueError, KeyError, StopIteration) as error:
        return str(error) or type(error).__name__
    except subprocess.TimeoutExpired as slow:
        return f"took longer than {slow.timeout // 60:.0f} minutes"


def due(note, now, every=timedelta(days=1)):
    """Whether a nightly task should run: once per night, and after a failure again every hour."""
    tried, done = (datetime.fromisoformat(note[k]) if note.get(k) else None for k in ("tried", "done"))
    if tried and note.get("problem"):
        return now - tried >= timedelta(hours=1)
    if not done:
        return True
    return now.hour >= NIGHT and now.date() - done.date() >= every


def upkeep(now=None):
    if not settings.path.exists():
        return
    now = now or datetime.now().astimezone()
    notes = json.loads(NOTES.read_text()) if NOTES.exists() else {}
    problems = {"services": "; ".join(filter(None, (attempt(heal), attempt(expiring))))}
    nightly = (
        ("backup", backup, timedelta(days=1)),
        ("logins", renew, timedelta(days=RENEW_DAYS)),
        ("ages", ages, timedelta(days=1)),
        ("cleanup", cleanup, timedelta(days=1)),
    )
    for name, task, every in nightly:
        note = notes.setdefault(name, {})
        if due(note, now, every):
            note["tried"] = now.isoformat(timespec="seconds")
            note["problem"] = attempt(task)
            if not note["problem"]:
                note["done"] = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
            save(NOTES, json.dumps(notes, indent=2) + "\n")
            print(name, note["problem"] or "ok", flush=True)
        problems[name] = note.get("problem", "")
    problems["logins"] = "; ".join(filter(None, (problems["logins"], problems.pop("ages"))))
    problems |= {
        "disk": attempt(disk),
        "jobs": attempt(jobs),
        "polling": attempt(polling),
        "configurations": attempt(lambda: configurations(notes, now)),
    }
    save(NOTES, json.dumps(notes, indent=2) + "\n")
    if "health" in settings.get("COMPOSE_PROFILES").split(","):
        for name, problem in problems.items():
            if trouble := attempt(lambda name=name, problem=problem: report(name, problem)):
                print(trouble, flush=True)
    for name, problem in problems.items():
        if problem:
            print(f"{name}: {problem}", flush=True)
