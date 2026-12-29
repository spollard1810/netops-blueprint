"""What keeps an installation going without anyone: `sh setup.sh upkeep`, started every 15 minutes by systemd.

Every run restarts services that hang, a limited number of times, and reports to the health page, which alerts people
(deploy/compose/gatus.yaml).
Once a night it also makes a backup, renews the jobs' OpenBao logins when they are a month old, and removes what
upgrades left behind. `restore` turns an empty server into the backed-up one.
"""

import getpass
import json
import os
import shlex
import shutil
import subprocess
import tarfile
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import requests
import yaml

from tools import credentials
from tools.access import PROJECTS
from tools.credentials import CATALOG

from . import services, yours
from .address import expiring
from .services import (
    ROOT,
    STATE,
    Jobs,
    Stopped,
    Vault,
    compose,
    inside,
    replace,
    run,
    script,
    settings,
    sql,
)

RESTIC_IMAGE = (
    "restic/restic:0.20.0@sha256:93999df80d4ac6cb148e82d2ef1fe6a81996f17ff535e772723538211b31555a"
)
NOTES = STATE / "upkeep.json"
TFVARS = STATE / "gitops" / "setup.tfvars.json"
SCHEDULES = "inventory/schedules.yml"  # which recurring jobs run: a reviewed setting
STAGE = STATE / "backup-stage"
LOCAL = STATE / "backups"
PREVIOUS = STATE / "previous"  # in a backup made for an upgrade: the commit that ran before it
UPGRADE = (
    STATE / "upgrade.json"
)  # while one is not finished: the backup to go back to (install.safeguard)
RESTORING = STATE / "restoring.json"  # while a restore is not finished: what it needs to go on
# Databases are dumped and OpenBao makes its own snapshot; these volumes are copied as they are. The rest is rebuilt.
VOLUMES = (
    *("git", "media", "caddy-data", "runner", "runner-1", "runner-2", "runner-3", "runner-4"),
    *("oxidized-keys", "openbao-audit", "flows"),
)
NOT_KEPT = ("venv", "python", "bin", "backups", "restore", "replaced", RESTORING.name)
STAYS_IN_STATE = (*NOT_KEPT, "upkeep.lock", "setup.log")  # when a backup replaces what is here
NIGHT = 2  # o'clock, server time
RENEW_DAYS, VALID = 30, "2160h"
USED = (
    services.ADMIN / "openbao-logins.json"
)  # {role: accessor of the secret ID its jobs use}, which opens nothing
RESTARTS, STEADY = 3, timedelta(days=1)  # restarts of a service until it has stayed healthy that long


@contextmanager
def alone(wait=False):
    """Only one of installation, restore and upkeep at a time. Yields False when another one is running."""
    import fcntl

    STATE.mkdir(exist_ok=True)
    with open(STATE / "upkeep.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not wait:
                yield False
                return
            print("Another run is busy here, perhaps a timer; waiting for it", flush=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield True


# --- backup ----------------------------------------------------------------------------------------------------------


def databases(root=ROOT):
    listed = (root / "deploy/compose/postgres/databases").read_text(encoding="utf-8").splitlines()
    return [line.split()[1] for line in listed if line.startswith("database ")]


def folder():
    return settings.get("BACKUP_FOLDER") or str(LOCAL)


def same_disk(where):
    path = Path(where or "/nowhere")
    return path.is_dir() and path.stat().st_dev == ROOT.stat().st_dev


def offsite():
    """Somebody allowed it at the installation. The page goes on saying so, without an alert (gatus.yaml)."""
    if settings.get("BACKUP_FOLDER") and not same_disk(folder()):
        return ""
    return (
        "the backups are on this server only and are lost with it. "
        "Another folder: sh setup.sh onboard, Backups and health"
    )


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


def backup(*, upgrade=False):
    """Saves everything and checks what is saved. `upgrade`: as the one to go back to; returns its ID."""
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
        made = restic(
            *("backup", "--quiet", "--json", "/backup"),
            *(["--tag", "pre-upgrade"] if upgrade else []),
            *(part for name in NOT_KEPT for part in ("--exclude", f"/backup/files/state/{name}")),
            mounts=[
                f"{ROOT}:/backup/files:ro",
                *(f"{project}_{name}:/backup/volumes/{name}:ro" for name in volumes),
            ],
        )
    finally:
        shutil.rmtree(STAGE, ignore_errors=True)
    # The last three of each kind always stay: the one an unfinished upgrade can go back to, and those of upgrades that
    # followed each other on one day.
    restic(
        *("forget", "--quiet", "--prune", "--group-by", "host,paths,tags", "--keep-last", "3"),
        *("--keep-daily", "14", "--keep-weekly", "8", "--keep-monthly", "12"),
    )
    # Reads another part of the data every night: all of it once a month.
    restic("check", "--quiet", "--read-data-subset", f"{datetime.now().toordinal() % 30 + 1}/30")
    return json.loads(made.splitlines()[-1])["snapshot_id"] if upgrade else None


# --- back to a backup ------------------------------------------------------------------------------------------------


def unfinished():
    """What a restore that was cut off needs to go on, or {}."""
    return json.loads(RESTORING.read_text()) if RESTORING.exists() else {}


def choose():
    """What `restore` needs for a rollback, after the operator said yes to it. Nothing is changed here."""
    if begun := unfinished():
        where, password, replaces = begun["where"], begun["password"], begun["replaces"]
        noted = begun["snapshot"]
    elif not settings.path.exists():
        raise Stopped("Nothing is installed here. For an empty server: sh setup.sh restore FOLDER")
    else:
        where, password = folder(), settings.get("BACKUP_PASSWORD")
        replaces = settings.get("COMPOSE_PROJECT_NAME")
        noted = json.loads(UPGRADE.read_text())["snapshot"] if UPGRADE.exists() else ""
    access = {"where": where, "password": password}
    found = json.loads(
        restic("snapshots", "--json", "--tag", "pre-upgrade", "--host", "netops", **access)
    )
    if not found:
        raise Stopped(f"No pre-upgrade backup in {where}; nothing was changed")
    found.sort(key=lambda row: datetime.fromisoformat(row["time"]))
    chosen = next((row for row in found if row["id"] == noted), found[-1])
    print(f"Backups made before an upgrade, in {where}:")
    for row in found:
        when = datetime.fromisoformat(row["time"]).astimezone().strftime("%Y-%m-%d %H:%M")
        commit = restic(
            "dump", row["id"], f"/backup/files/state/{PREVIOUS.name}", check=False, **access
        )
        this = "   <- this one" if row is chosen else ""
        print(f"  {row['id'][:12]}   {when}   version {commit.strip()[:10] or 'unknown'}{this}")
    print(
        "It replaces this installation. What happened after it is lost here: changes in NetBox and Git, and the history "
        "of what was seen. The switches keep what they have, and nothing is sent to them."
    )
    if edits := run("git", "status", "--porcelain", check=False).splitlines():
        print("Also lost, because it is not committed: " + ", ".join(line[3:] for line in edits))
    answer = input("Type yes to go on, or the ID of another one: ").strip().lower()
    if answer != "yes":
        chosen = next((row for row in found if row["id"][:12] == answer[:12]), None)
        if not chosen:
            raise Stopped("Nothing was changed")
    return where, password, chosen["id"], replaces


def restore(where, password="", snapshot="latest", replaces=""):
    """This server becomes the backed-up one, with the version it ran. The old server must stay off.

    `replaces`: the project of the installation that goes (rollback). Without it this server has to be empty.

    What can fail without a loss comes first. From the moment something is removed, RESTORING says how to go on, and the
    same command can be given again. The files of this folder change last: until then it is this version that goes on.
    """
    begun = unfinished()
    if not (replaces or begun):
        if settings.path.exists():
            raise Stopped("There is an installation here already. Restore onto an empty server.")
        if (ROOT / ".git").exists() and run("git", "status", "--porcelain"):
            raise Stopped("This folder has changes; use a fresh copy of the repository.")
    where = os.path.abspath(where)
    if not os.path.exists(os.path.join(where, "config")):
        raise Stopped(f"{where} is not a backup folder")
    password = password or os.environ.get("BACKUP_PASSWORD") or getpass.getpass("Backup password: ")
    found = json.loads(restic("snapshots", "--json", snapshot, where=where, password=password))
    if not found:
        raise Stopped(f"No matching backup in {where}")
    snapshot, target = found[0]["id"], STATE / "restore"
    if not (begun.get("files") and begun["snapshot"] == snapshot):
        if begun:
            replace(RESTORING, json.dumps(begun | {"files": []}))
        print(f"Reading the backup of {found[0]['time'][:16].replace('T', ' ')}", flush=True)
        _load(where, password, snapshot, replaces, begun, target)
    _take_over(target, unfinished()["files"])
    _discard(target)
    _discard(STATE / "replaced")
    RESTORING.unlink()


# NetBox's queue is in no backup, but its list of jobs is: it would wait for ever for what that says will run. NetBox plans
# anew what recurs. And what a switch and NetBox had in common then may have been changed on the switch since: NetBox looks
# again, and only shows where they differ.
LOADED = (
    # Without NetBox its database is there all the same, and empty.
    "DO $$ BEGIN IF to_regclass('public.core_job') IS NOT NULL THEN "
    "UPDATE core_job SET status = 'errored', completed = now(), error = 'Ended by the restore of a backup' "
    "WHERE status IN ('pending', 'scheduled', 'running'); END IF; END $$",
    "DO $$ BEGIN IF (SELECT count(*) FROM information_schema.columns WHERE table_name = 'netops_netbox_switchports' "
    "AND table_schema = 'public' AND column_name IN ('agreed', 'differences')) = 2 THEN "
    "UPDATE netops_netbox_switchports SET agreed = '', digest = '', differences = '[]'; END IF; END $$",
)


def _load(where, password, snapshot, replaces, begun, target):
    """The data of the backup in new volumes, and its files in `target`."""

    def read(path, *mounts):
        restic(
            *("restore", "--quiet", f"{snapshot}:{path}", "--target", "/restore"),
            where=where,
            password=password,
            mounts=mounts,
        )

    _discard(target)
    target.mkdir(mode=0o700)
    read("/backup/files", f"{target}:/restore")
    _own(target)
    staged = target / "state" / STAGE.name
    volumes = (staged / "volumes").read_text().split()
    if len(set(volumes)) != len(volumes) or not set(volumes) <= set(VOLUMES):
        raise Stopped("The backup's list of volumes is not valid")
    # Restic lists a missing directory as empty, and restoring one would leave its volume empty.
    listing = restic("ls", "--json", snapshot, "/backup/volumes", where=where, password=password)
    held = {
        row["path"]: row["type"]
        for row in map(json.loads, listing.splitlines())
        if row.get("struct_type") == "node" and row["path"] != "/backup/volumes"
    }
    if held != {f"/backup/volumes/{name}": "dir" for name in volumes}:
        raise Stopped("The backup's volumes do not match its list of volumes")
    if volumes:  # every byte, while there still is something to stay with
        restic("dump", snapshot, "/backup/volumes", where=where, password=password, output=os.devnull)
    before = _before_upgrade(target)

    # From here on everything is the backup's: its deploy/compose, its passwords.
    settings.path, settings.folder = target / "state/foundation/compose.env", target
    try:
        settings.set(BACKUP_FOLDER=where)
        if not replaces:
            address = os.environ.get("EDGE_LAN_ADDRESS", "")
            settings.set(EDGE_LAN_ADDRESS=address, EDGE_TAILNET_ADDRESS="")
        (target / "state/foundation/initialized").unlink(missing_ok=True)
        compose("pull", "--quiet", "--policy", "missing", "postgres", "openbao", "gitea")
        project = settings.get("COMPOSE_PROJECT_NAME")
        if not (replaces or begun) and (there := _of(project, "volume")):
            raise Stopped(
                "This server still has data of this installation. If the backup is to replace it: docker volume rm "
                + " ".join(there)
            )
        clears = {project, *filter(None, (replaces, *begun.get("clears", [])))}
        command = shlex.join(["sh", "setup.sh", *(["rollback"] if replaces else ["restore", where])])
        begun = {"command": command, "where": where, "password": password, "snapshot": snapshot}
        begun |= {"replaces": replaces, "clears": sorted(clears)}
        with _between_jobs(replaces) if replaces else nullcontext():
            replace(RESTORING, json.dumps(begun))
            for name in clears:
                _clear(name, "container")
        for name in clears:
            _clear(name, "network", "volume")
        for name in volumes:
            label = "com.docker.compose"
            run(
                *("docker", "volume", "create", "--label", f"{label}.project={project}"),
                *("--label", f"{label}.volume={name}", f"{project}_{name}"),
            )
        if volumes:
            # From their parent, so that restic also restores the owner and mode of each volume's root.
            read("/backup/volumes", *(f"{project}_{name}:/restore/{name}" for name in volumes))
        print("Loading the databases", flush=True)
        compose("up", "-d", "--wait", "postgres")
        compose("run", "--rm", "-T", "db-init")
        for name in databases(target):
            with open(staged / f"{name}.dump", "rb") as dump:
                compose(
                    *("exec", "-T", "postgres", "pg_restore", "-U", "postgres", "-d", name),
                    *("--clean", "--if-exists", "--exit-on-error"),
                    source=dump,
                )
        for statement in LOADED:
            sql("netbox", statement)
        print("Loading the secrets store", flush=True)
        _restore_store(staged / "openbao.snapshot")
        if before:
            # The new version may have been merged already when this backup was made.
            repository = f"/data/git/repositories/{services.BLUEPRINT}.git"
            compose(
                *("run", "--rm", "--no-deps", "-T", "--user", "git", "--entrypoint", "git", "gitea"),
                *("-C", repository, "update-ref", "refs/heads/main", before),
            )
        compose("down", "--remove-orphans")  # they use files in `target`
    finally:
        del settings.path, settings.folder
    shutil.rmtree(staged)
    files = [new.name for new in target.iterdir() if new.name != "state"]
    files += [
        f"state/{new.name}" for new in (target / "state").iterdir() if new.name not in STAYS_IN_STATE
    ]
    replace(RESTORING, json.dumps(begun | {"files": files}))


def _before_upgrade(checkout):
    """The commit that ran before an upgrade, when the backup was made for one, with its files in `checkout`: the new
    version's may have been there already."""
    noted = checkout / "state" / PREVIOUS.name
    if not noted.exists():
        return ""
    commit = noted.read_text().strip()
    noted.unlink()

    def git(*args, **more):
        return run("git", *args, cwd=checkout, **more).strip()

    # Settings that were merged and not applied yet come along. Answers of an unfinished onboarding stay.
    if not (edited := yours.edited(checkout)):
        git("merge", "-q", "--ff-only", commit, check=False)
    if edited or git("rev-parse", "HEAD") != commit:
        git("reset", "-q", "--hard", commit)
        git("clean", "-q", "-fd")
    return commit


def _of(project, kind):
    """The containers, networks or volumes of an installation."""
    every = ("-a",) if kind == "container" else ()
    label = f"label=com.docker.compose.project={project}"
    return run("docker", kind, "ls", "-q", *every, "--filter", label).split()


def _clear(project, *kinds):
    for kind in kinds:
        if found := _of(project, kind):
            run("docker", kind, "rm", *(["--force"] if kind == "container" else []), *found)


@contextmanager
def _between_jobs(project):
    """No job is at work on a switch in here, and none starts. One that was cut off would leave the switch to put back all it
    had before, also what somebody typed since. The same wait as at an upgrade (automation/foundation.sh)."""
    ours = f"label=com.docker.compose.project={project}"
    runner = run(
        *("docker", "container", "ls", "-aq", "--filter", ours),
        *("--filter", "label=com.docker.compose.service=runner"),
    ).split()
    if not runner:
        yield
        return
    hold = f"{project}-hold"
    run("docker", "rm", "-f", hold, check=False)
    print("Waiting until no job is at work on a switch", flush=True)
    try:
        run(
            *("docker", "run", "-d", "--name", hold, "--network", "none", "--user", "semaphore"),
            *("-v", f"{project}_runner:/lock", "--entrypoint", "sh"),
            run("docker", "inspect", "--format", "{{.Image}}", runner[0]).strip(),
            *("-c", "exec 9>> /lock/netops-writer.lock; flock -w 1800 9 && echo held && sleep 3600"),
        )
        while "held" not in run("docker", "logs", hold):
            state = run("docker", "inspect", "--format", "{{.State.Running}} {{.State.ExitCode}}", hold)
            if not state.startswith("true"):
                raise Stopped(
                    (
                        "A job has been at work on a switch for half an hour"
                        if state.split()[1] == "1"
                        else "Nobody can tell whether a job is at work on a switch"
                    )
                    + "; nothing was removed. See Semaphore. If that does not help: sh automation/foundation.sh stop ends "
                    "every job, and a switch one is at work on then puts back all it had before"
                )
            time.sleep(1)
        yield
    finally:
        run("docker", "rm", "-f", hold, check=False)


def _own(path):
    """What restic wrote belonged to the users of the old server."""
    run(
        *("docker", "run", "--rm", "--network", "none", "--entrypoint", "chown"),
        *("-v", f"{path}:/restore", RESTIC_IMAGE, "-R", f"{os.getuid()}:{os.getgid()}", "/restore"),
    )


def _discard(path):
    if path.exists():
        _own(path)
        shutil.rmtree(path)


def _take_over(target, files):
    """The files of the backup take the place of those here. Only renames, so it is over in a moment; if it is cut off all
    the same, it goes on with what is left. `files`: everything the backup has."""
    gone = STATE / "replaced"
    gone.mkdir(mode=0o700, exist_ok=True)

    def away(path):
        shutil.move(path, gone / str(path.relative_to(ROOT)).replace("/", "-"))

    stays = {STATE, *(STATE / name for name in STAYS_IN_STATE)}
    for old in (*ROOT.iterdir(), *STATE.iterdir()):
        if old not in stays and str(old.relative_to(ROOT)) not in files:
            away(old)
    # What can go on with a restore comes last. setup.sh is never missing: a file replaces another one in one step.
    for name in sorted(files, key=("tools", "setup.sh").__contains__):
        new, old = target / name, ROOT / name
        if os.path.lexists(new):
            if os.path.lexists(old) and name != "setup.sh":
                away(old)
            shutil.move(new, old)


def _restore_store(snapshot):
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
    with open(snapshot, "rb") as data:
        inside(
            *("openbao", "sh", "-c"),
            "cat > /tmp/snapshot && bao operator raft snapshot restore -force /tmp/snapshot; r=$?; rm -f /tmp/snapshot; exit $r",
            env={"BAO_TOKEN": made["root_token"]},
            source=data,
        )
    compose("restart", "openbao")
    store.ready()


# --- the rest of the night -------------------------------------------------------------------------------------------


def renew():
    """New OpenBao logins for the jobs. `retire` ends the old ones later: a job that is starting may hold one."""
    store, semaphore = Vault(), Jobs()
    for role, project in PROJECTS.items():
        base = f"auth/approle/role/netops-{role}"
        role_id = store.bao("read", "-field=role_id", f"{base}/role-id").strip()
        made = store.bao("write", "-format=json", f"{base}/secret-id", f"ttl={VALID}")
        made = json.loads(made)["data"]
        login = json.dumps({"role_id": role_id, "secret_id": made["secret_id"]})
        store.bao(
            "write", "-field=token", "auth/approle/login", "-", data=login
        )  # works, or stops here
        semaphore.set_secret(project, made["secret_id"])
        used = json.loads(USED.read_text()) if USED.exists() else {}
        replace(USED, json.dumps(used | {role: made["secret_id_accessor"]}, indent=2) + "\n")


def retire(now=None):
    """End the logins renew() has replaced, an hour after it did: a job reads its secrets when it starts. One that a person
    made (automation/openbao.sh approle) lasts longer than those of renew(), and stays."""
    store, now = Vault(), now or datetime.now(UTC)
    used = json.loads(USED.read_text()) if USED.exists() else {}
    hours = int(VALID.removesuffix("h"))
    for role, accessor in used.items():
        base = f"auth/approle/role/netops-{role}"
        found = {}
        for one in json.loads(store.bao("list", "-format=json", f"{base}/secret-id")):
            look = (f"{base}/secret-id-accessor/lookup", f"secret_id_accessor={one}")
            found[one] = json.loads(store.bao("write", "-format=json", *look))["data"]
        if accessor not in found:
            raise Stopped(
                f"OpenBao does not know the login that the jobs of {PROJECTS[role]} use. Whether they still run is on the "
                "health page under Jobs"
            )

        def made(one, found=found):
            return datetime.fromisoformat(found[one]["creation_time"][:19] + "+00:00")

        if now - made(accessor) < timedelta(hours=1):
            continue
        for one, about in found.items():
            if made(one) < made(accessor) and about["secret_id_ttl"] == hours * 3600:
                store.bao("write", f"{base}/secret-id-accessor/destroy", f"secret_id_accessor={one}")


# Logins of other systems, which nobody here can renew: where each is changed (docs/server.md, Change a login).
BORROWED = {
    "solarwinds/read": "SolarWinds",
    "solarwinds/write": "SolarWinds, for adding devices",
    "ion/read": "Palo Alto SD-WAN",
    "meraki/read": "Meraki",
    "cloudvision/read": "CloudVision",
    "panos/read": "PAN-OS",
    "updater/read": "camera updater's database",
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
    # A token made for a year, the longest CloudVision gives, has a month left then.
    limit = int(settings.get("LOGIN_MAX_DAYS") or 330)
    integrations = {path: path for path in credentials.load()["paths"] if path.startswith("api-")}
    names = BORROWED | integrations
    if settings.get("SETTINGS_REMOTE"):
        names["settings/propose"] = "GitHub token of the settings"
    return aged({name: store.stored_at(path) for path, name in names.items()}, limit, datetime.now(UTC))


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


def record(notes):
    """Keep the notes for the next run."""
    replace(NOTES, json.dumps(notes, indent=2) + "\n")


def compare_again():
    """After an installation the last comparison with Git (drift) says nothing any more. Call it with alone()."""
    notes = json.loads(NOTES.read_text()) if NOTES.exists() else {}
    if notes.pop("drift", None):
        record(notes)


def _container(name):
    """[state, restart policy, health] of a service's running container as Docker has it now; [] without one."""
    found = compose("ps", "-q", name).split()
    if not found:
        return []
    fields = (
        "{{.State.Status}} {{.HostConfig.RestartPolicy.Name}} "
        "{{if .State.Health}}{{.State.Health.Status}}{{end}}"
    )
    return run("docker", "inspect", "--format", fields, found[0]).split()


def heal(notes, now, patience=180):
    """Restart services that run but stopped answering, and say what is still not running afterwards.

    A service is restarted at most RESTARTS times until it has stayed healthy for STEADY. Each attempt is written down
    before it is made, so that neither a later run nor one after a crash starts over. A service somebody stopped or
    paused, or whose restart policy they changed, is left alone.
    """
    from .install import waits

    listed = json.loads(compose("config", "--format", "json"))["services"]
    expected = {name for name, service in listed.items() if service.get("restart") == "unless-stopped"}
    tried = notes.setdefault("restarts", {})
    restarted = set()

    def one_job(name):
        return name == "ci" or name.startswith("runner")

    def look():
        return compose("ps", "-a", "--format", "{{.Service}} {{.State}} {{.Health}}").splitlines()

    if waits():  # the files here may name services that the version which runs does not have
        expected &= {row.split()[0] for row in look() if row.strip()}

    def broken(rows):
        # A runner ends after every job and is back in seconds: one that restarts is only named if it does so every time.
        # Any other service that restarts is broken, also when it runs for a moment in between.
        problems = down(expected, rows)
        for _ in range(4):
            if not any(state == "restarting" and one_job(name) for name, state in problems.items()):
                break
            time.sleep(3)
            again = down(expected, look())
            problems = {
                name: state
                for name, state in problems.items()
                if state != "restarting" or not one_job(name) or name in again
            }
        return problems

    def spent(name):
        return len(tried.get(name, {}).get("attempts", [])) >= RESTARTS

    def bounce(name):
        restarted.add(name)  # also when the command fails: it may have got half way
        compose("restart", "--no-deps", name, timeout=300)

    def restart(name):
        if _container(name) != ["running", "unless-stopped", "unhealthy"]:
            return  # stopped, paused, switched off or answering again
        entry = tried.setdefault(name, {"attempts": []})
        entry["attempts"].append(now.isoformat(timespec="seconds"))
        entry.pop("healthy", None)
        record(notes)  # first: a restart that cannot be written down is not made
        print("restarting", name, flush=True)
        bounce(name)
        # What shares its network has to follow it, as far as it runs.
        for other, service in listed.items():
            follows = service.get("depends_on", {}).get(name, {}).get("restart")
            if follows and _container(other)[:2] == ["running", "unless-stopped"]:
                bounce(other)

    rows = look()
    states = {" ".join(row.split()) for row in rows}
    for name in list(tried):
        if states & {f"{name} running healthy", f"{name} running"}:
            since = tried[name].setdefault("healthy", now.isoformat(timespec="seconds"))
            if now - datetime.fromisoformat(since) >= STEADY:
                del tried[name]
        else:
            tried[name].pop("healthy", None)

    problems = broken(rows)
    failed = []
    for name, state in problems.items():
        if state == "hanging" and not spent(name):
            if trouble := attempt(lambda name=name: restart(name)):
                failed.append(f"restarting {name} failed: {trouble}")
    late = []
    if restarted:
        deadline = time.monotonic() + patience
        # A service that was just started is "running starting" until it answers.
        while late := sorted(
            row.split()[0]
            for row in compose("ps", "--format", "{{.Service}} {{.Health}}").splitlines()
            if row.split()[1:] == ["starting"] and row.split()[0] in restarted
        ):
            if time.monotonic() > deadline:
                break
            time.sleep(5)
        problems = broken(look())
    said = [
        f"{name} is {state}"
        + (
            f" after {RESTARTS} restarts, no more until it stays healthy for a day"
            f" (docker compose logs {name})"
            if state == "hanging" and spent(name)
            else ""
        )
        for name, state in problems.items()
    ]
    if late:
        said.append(f"did not come back after a restart: {', '.join(late)}")
    return "; ".join(said + failed)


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


def schedules(text=None):
    """The jobs whose schedule runs: SCHEDULES (`text`: another version of it). An installation that has no such file yet
    goes on with what an older version noted in its state."""
    path = ROOT / SCHEDULES
    if text is None and not path.exists():
        return json.loads(TFVARS.read_text()).get("schedules", []) if TFVARS.exists() else []
    problem = f"{SCHEDULES} needs one line `schedules: [...]` with names of jobs that automation/catalog.yml gives a schedule"
    try:
        found = yaml.safe_load(path.read_text(encoding="utf-8") if text is None else text)
    except yaml.YAMLError as error:
        raise Stopped(f"{problem}:\n{error}") from None
    if not isinstance(found, dict) or found.keys() != {"schedules"}:
        raise Stopped(problem)
    listed = found["schedules"]
    jobs = yaml.safe_load(CATALOG.read_text(encoding="utf-8"))["jobs"]
    if not isinstance(listed, list) or not all(isinstance(name, str) for name in listed):
        raise Stopped(problem)
    if wrong := [name for name in listed if "schedule" not in jobs.get(name, {})]:
        raise Stopped(f"{problem}, unlike {', '.join(wrong)}")
    return listed


def _overdue(expected, active, last, now):
    """Use two collection intervals as the deadline. Give new schedules one full grace period."""
    problems = []
    for name in set(last) - expected.keys():
        del last[name]
    for name, cron in expected.items():
        if name not in active:
            problems.append(f"{name}: schedule missing or disabled")
            continue
        minute, hour, *_ = cron.split()
        # The catalog uses quarter-hourly, hourly and daily jobs. This never launches a task.
        interval = timedelta(days=1) if hour != "*" else timedelta(hours=1)
        if minute.startswith("*/"):
            interval = timedelta(minutes=int(minute[2:]))
        success = active[name]
        if success and (name not in last or success > datetime.fromisoformat(last[name])):
            last[name] = success.isoformat()
        since = datetime.fromisoformat(last.setdefault(name, now.isoformat()))
        if now - since > 2 * interval:
            problems.append(f"{name}: no successful job for over {2 * interval}")
    return problems


def jobs(notes, now):
    semaphore = Jobs()
    names, waiting, running = [], [], []
    enabled = schedules()
    catalog = yaml.safe_load(CATALOG.read_text(encoding="utf-8"))["jobs"] if enabled else {}
    expected = {name: catalog[name]["schedule"] for name in enabled}
    active = {}
    for project in semaphore.http.call("GET", "/projects"):
        base = f"/project/{project['id']}"
        rows = semaphore.http.call("GET", base + "/schedules") or []
        tasks = semaphore.http.call("GET", base + "/tasks/last?limit=200") or []
        scheduled = {row["template_id"] for row in rows if row["active"]}
        names += failing_jobs(tasks, scheduled)
        waiting += stuck(tasks, now)
        if not scheduled:
            continue
        templates = semaphore.http.call("GET", base + "/templates") or []
        watched = {
            t["id"]: t["name"] for t in templates if t["id"] in scheduled and t["name"] in expected
        }
        for name in watched.values():
            active[name] = None
        for task in tasks:
            name = watched.get(task["template_id"])
            if not name:
                continue
            if task["status"] == "success" and active[name] is None:
                active[name] = datetime.fromisoformat(task.get("end") or task["created"])
            if task["status"] == "running" and now - datetime.fromisoformat(
                task["created"]
            ) > timedelta(hours=1):
                running.append(name)
    problems = [f"failed twice in a row: {', '.join(names)}"] if names else []
    if waiting:
        problems.append(f"waiting for over an hour, nothing runs them: {', '.join(waiting)}")
    if running:
        problems.append(f"running for over an hour: {', '.join(running)}")
    problems.extend(_overdue(expected, active, notes.setdefault("jobs", {}), now))
    return "; ".join(problems)


# Minutes between two runs, and since one went well (or the first was planned), of every job NetBox repeats.
REPEATED = """
SELECT name, max(interval), extract(epoch FROM now() - coalesce(max(completed) FILTER (WHERE status = 'completed'), min(created)))::bigint
FROM core_job WHERE interval > 0 GROUP BY name HAVING max(created) > now() - interval '7 days'
"""


def netbox_jobs(notes):
    """NetBox's own jobs: imports, endpoints, what was changed on switches. One is late after two intervals, an hour at least.
    Named from the second time on: after a pause of the server they all are, for a moment."""
    if "netbox" not in settings.get("COMPOSE_PROFILES").split(","):
        return ""
    late = [
        name
        for name, minutes, age in sql("netbox", REPEATED)
        if int(age) > max(3600, 2 * 60 * int(minutes))
    ]
    before, notes["netbox_jobs"] = notes.get("netbox_jobs", []), late
    if not (still := sorted(set(late) & set(before))):
        return ""
    return f"no successful run in NetBox lately, Operations > Jobs there says why: {', '.join(still)}"


def behind(ages, limit):
    """What to say when Netdisco cannot keep up. `ages`: seconds since each switch was last read. A few old ones are
    switches that do not answer, which SolarWinds reports; many at once are ours."""
    late = [age for age in ages if age > limit]
    if late and len(late) == len(
        ages
    ):  # also a single one: NetBox then keeps the last known state (netops_inventory.states)
        return (
            f"no switch was read over SNMP for {limit // 60} minutes ({len(ages)} in Netdisco): Netdisco has no way to them, or "
            "they no longer take its login"
        )
    if len(late) < 3 or len(late) * 10 < len(ages):
        return ""
    return (
        f"{len(late)} of {len(ages)} switches were not read for {limit // 60} minutes: Netdisco has more to do than time, "
        "or no way to them (docs/scale.md, Polling)"
    )


def polling(notes, now):
    if "netdisco" not in settings.get("COMPOSE_PROFILES").split(","):
        return ""
    query = "SELECT host(ip), extract(epoch FROM now() - last_macsuck)::bigint FROM device"
    limit = int(settings.get("NETDISCO_MAX_AGE") or 2400)
    since = notes.get("initial_mac", {})
    pending, ages = {}, []
    for address, age in sql("netdisco", query):
        if age:
            ages.append(int(age))
        else:
            pending[address] = since.get(address) or now.isoformat()
    notes["initial_mac"] = pending
    missing = sum(
        (now - datetime.fromisoformat(start)).total_seconds() > limit for start in pending.values()
    )
    initial = (
        f"{missing} devices without a first MAC collection after {limit // 60} minutes"
        if missing
        else ""
    )
    return "; ".join(filter(None, (initial, behind(ages, limit))))


# Switches that came in with an import and still wait for their lines (netops_netbox/states.py): no fault, NetOps > Start counts them.
WAITING = "SELECT name FROM dcim_device WHERE custom_field_data->>'netops_state' = 'pre_config'"


def unsaved(listed, saved, since, now, patience=timedelta(hours=26)):
    """Switches without a new configuration for over a day. `saved`: {name: when it was last archived}; `since`: {name:
    when it was first found missing}, kept between runs because a restart of Oxidized forgets `saved`."""
    missing = listed - saved.keys()
    for name in set(since) - missing:
        del since[name]
    for name in missing:
        since.setdefault(name, now.isoformat(timespec="seconds"))
    stale = {name for name in listed & saved.keys() if now - saved[name] > patience}
    old = sorted(
        stale | {name for name in missing if now - datetime.fromisoformat(since[name]) > patience}
    )
    if not old:
        return ""
    # Whoever reaches the health page can read it, without a login: it gets a number, the names stay in this server's journal.
    print(f"no configuration for over a day: {', '.join(old)}", flush=True)
    return (
        f"no configuration for over a day from {len(old)} of {len(listed)} switches. Which: journalctl -u netops-upkeep. "
        "Why: sh automation/foundation.sh logs oxidized (login refused, another hostname, not reachable)"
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
        print(f"the switch login was refused by {refused.strip()}", flush=True)
        return (
            "backups have stopped: the switches refuse the login. One of them is tried every hour, so that the account is "
            "not locked. Enter the right password: sh setup.sh onboard, step 6"
        )
    listed, _, saved = inside("oxidized", "sh", "-c", look).partition("\n\n")
    rows = (json.loads(line) for line in saved.splitlines() if line)
    times = {name: datetime.fromisoformat(when) for name, when in rows}
    names = set(listed.split())
    if "netbox" in settings.get("COMPOSE_PROFILES").split(","):
        # One that was backed up before is missed, whatever its state says.
        names -= {row[0] for row in sql("netbox", WAITING)} - times.keys()
    return unsaved(names, times, notes.setdefault("unsaved", {}), now)


def following(notes, now):
    """Whether what is merged in the settings still reaches the platform (yours.sync, every minute)."""
    seen = yours.noted(yours.SEEN)
    first = notes.setdefault("settings_since", now.isoformat(timespec="seconds"))
    problems = []
    if now - datetime.fromisoformat(seen.get("done") or first) > timedelta(hours=1):
        problems.append(
            "merged settings are not followed for over an hour. Why: journalctl -u netops-settings"
        )
    if (since := seen.get("waiting")) and now - datetime.fromisoformat(since) > timedelta(days=1):
        problems.append(
            "merged settings wait for their second approval for over a day: settings/main in network/blueprint"
        )
    return "; ".join(problems)


def standard(notes):
    """NetBox renders from its own copy of the standard, which it fetches when Gitea tells it of a merge. Gitea says so only
    once: after one that NetBox missed, this has it fetched. A source that somebody switched off stays as it is."""
    services.git("fetch", "-q", services.GITEA_REPO, "main")
    head = services.git("rev-parse", "FETCH_HEAD:standards").strip()
    note = notes.setdefault("standard", {})
    api = services.netbox()
    found = api.call("GET", "core/data-sources/?name=Standards")["results"]
    if not found or not found[0]["enabled"]:
        return ""
    source = found[0]["id"]
    rows = api.call("GET", f"core/data-files/?source_id={source}&limit=1000")["results"]
    there = {row["path"]: row["hash"] for row in rows if row["path"].startswith("standards/")}
    if there == _hashes(head):
        note.clear()
        return ""
    if note.get("asked") == head:  # by the run before this one, a quarter of an hour ago
        return (
            "NetBox does not have the merged standard: Operations > Data sources > Standards says why"
        )
    api.call("POST", f"core/data-sources/{source}/sync/")
    note["asked"] = head
    return ""


def configurations_seen(notes):
    """The same for the configurations of the switches, from which NetOps > Changed on switches is made: NetBox fetches them
    when Gitea tells it of new ones, and Gitea says so once."""
    note = notes.setdefault("observed", {})
    newest = services.gitea().call("GET", "/repos/network/observed-state/branches/main", missing=True)
    found = services.netbox().call("GET", "core/data-sources/?name=Observed%20state")["results"]
    if not newest or not found or not found[0]["enabled"]:
        return ""
    made, had = newest["commit"]["timestamp"], found[0]["last_synced"]
    if had and datetime.fromisoformat(had) >= datetime.fromisoformat(made):
        note.clear()
        return ""
    head = newest["commit"]["id"]
    if note.get("asked") == head:
        return "NetBox does not have the newest configurations of the switches: Operations > Data sources > Observed state says why"
    # The notice for a commit of this moment may still be on its way.
    if datetime.now(UTC) - datetime.fromisoformat(made) > timedelta(minutes=5):
        services.netbox().call("POST", f"core/data-sources/{found[0]['id']}/sync/")
        note["asked"] = head
    return ""


def _hashes(folder):
    """{path: SHA-256} of what is in standards/ at this commit's tree."""
    packed = STATE / "standard.tar"
    try:
        services.git("archive", "--format=tar", "--prefix=standards/", "-o", packed, folder)
        with tarfile.open(packed) as files:
            return {
                one.name: sha256(files.extractfile(one).read()).hexdigest()
                for one in files
                if one.isfile()
            }
    finally:
        packed.unlink(missing_ok=True)


def drift():
    """Whether Semaphore, NetBox and Gitea still are as the files here say: the plans of the scripts that make them so, once
    a night. Nothing is applied. How many, not which: the health page has no sign-in."""
    from .install import _installed, netbox_plan

    if not _installed():  # the files here are of a version that still waits, not of the one that runs
        return ""
    problems, differ = [], []
    for name, what in services.PLANS.items():
        try:
            if "Plan sha256" in script(name, "plan"):
                differ.append(what)
        except Stopped as problem:
            print(f"{what}: {problem}", flush=True)
            problems.append(f"{what} could not be compared with Git")
    if any(netbox_plan().values()):
        differ.append("Fields, links and tags in NetBox")
    if differ:
        problems.append(
            f"not as in Git: {', '.join(differ)}. sh setup.sh apply shows what, and asks before it changes it"
        )
    return "; ".join(problems)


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
    except subprocess.TimeoutExpired as slow:
        return f"took longer than {slow.timeout // 60:.0f} minutes"
    except Exception as error:
        return str(error) or type(error).__name__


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
    problems = {
        "services": "; ".join(filter(None, (attempt(lambda: heal(notes, now)), attempt(expiring))))
    }
    nightly = (
        ("backup", backup, timedelta(days=1)),
        ("logins", renew, timedelta(days=RENEW_DAYS)),
        ("retired", retire, timedelta(days=1)),
        ("ages", ages, timedelta(days=1)),
        ("cleanup", cleanup, timedelta(days=1)),
        ("drift", drift, timedelta(days=1)),
    )
    for name, task, every in nightly:
        note = notes.setdefault(name, {})
        if due(note, now, every):
            note["tried"] = now.isoformat(timespec="seconds")
            note["problem"] = attempt(task)
            if not note["problem"]:
                note["done"] = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
            if trouble := attempt(lambda: record(notes)):
                print(trouble, flush=True)
            print(name, note["problem"] or "ok", flush=True)
        problems[name] = note.get("problem", "")
    logins = (problems["logins"], problems.pop("retired"), problems.pop("ages"))
    problems["logins"] = "; ".join(filter(None, logins))
    told = (
        attempt(lambda: following(notes, now)),
        attempt(lambda: standard(notes)),
        attempt(lambda: configurations_seen(notes)),
        problems.pop("drift"),
    )
    problems["settings"] = "; ".join(filter(None, told))
    problems |= {
        "disk": attempt(disk),
        "offsite": attempt(offsite),
        "jobs": "; ".join(
            filter(None, (attempt(lambda: netbox_jobs(notes)), attempt(lambda: jobs(notes, now))))
        ),
        "polling": attempt(lambda: polling(notes, now)),
        "configurations": attempt(lambda: configurations(notes, now)),
    }
    # A full disk must not keep the health page from hearing about it.
    problems["disk"] = "; ".join(filter(None, (problems["disk"], attempt(lambda: record(notes)))))
    if "health" in settings.get("COMPOSE_PROFILES").split(","):
        for name, problem in problems.items():
            if trouble := attempt(lambda name=name, problem=problem: report(name, problem)):
                print(trouble, flush=True)
    for name, problem in problems.items():
        if problem:
            print(f"{name}: {problem}", flush=True)
