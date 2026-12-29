"""Release gate: an installation's life on one disposable lab/vm.sh 24.04 guest, with the real setup.sh.

    python -m lab.release_install before   check, install, interrupted, resumed, repeated
    (the gate owner reboots the guest)
    python -m lab.release_install after    services and sign-ins after the reboot; upgrade from a
                                           synthetic work Git repository on this guest, approved late by an
                                           independent synthetic reviewer and interrupted; rollback,
                                           interrupted too; roles

Both refuse any other machine. Only synthetic identities exist, and no password, key or token is printed
or published.
"""

import getpass
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import requests

from lab import release_review
from lab.release_evidence import publish
from tools import access, netbox_access
from tools.setup import services as s
from tools.setup import upkeep

CHECKOUT = Path("/home/netadmin/netops")
FIXTURE = Path("/home/netadmin/netops-release-install")
NOTES = FIXTURE / "before.json"
BOOT = Path("/proc/sys/kernel/random/boot_id")
INSTALLED = s.STATE / "installed"
STAGE = re.compile(r"\[\d+/\d+\] ")
# Before the platform has a Git repository, before it has a secrets store, and when that store has been made: by then every
# kind of credential exists and has to survive it.
INTERRUPTS = ("Git server", "NetBox logins", "Configuration views")
WAITS = "needs somebody's approval"  # what setup prints while a new version waits
REQUIRED = {
    "compose.env:OPENBAO_SEAL_KEY",
    "foundation/admin/openbao-recovery.json",
    "foundation/admin/gitea-token-admin",
    "foundation/admin/netbox-token",
    "foundation/admin/archive-age.key",
    "store:netbox/read",
}
# Not credentials: a lock, which sign-in each job uses now, a list of projects, and settings that say where things are or
# that grow later.
VOLATILE = {"openbao.lock", "openbao-logins.json", "semaphore-logins"}
MUTABLE = {
    "BACKUP_FOLDER",
    "COMPOSE_PROFILES",
    "EDGE_LAN_ADDRESS",
    "EDGE_TAILNET_ADDRESS",
    "NETOPS_PROXY",
    "NETOPS_NO_PROXY",
}
STORE = (
    *("netbox/read", "netbox/write", "netbox/journal", "agreed/write"),
    *("netdisco/read", "netdisco/queue"),
    *("archive/write", "archive/read", "observed/read", "settings/propose"),
)
# Every account a fresh installation makes. Anything else is an identity nobody asked for.
ACCOUNTS = {
    "Gitea": ["bootstrap", "netops-observer", "netops-proposer", "semaphore"],
    "NetBox": [
        *("admin", "gitea-sync", "netops-agreed", "netops-flows", "netops-journal"),
        *("netops-read", "netops-write"),
    ],
    "Semaphore": ["admin", "netbox"],
    "OpenBao": sorted(f"netops-{role}" for role in access.PROJECTS),
}
RELEASED = "gitops/README.md"
MARKER = "Synthetic release of the lifecycle gate."
TAG_BEFORE, TAG_AFTER = "release-lab-before-upgrade", "release-lab-after-upgrade"


NUMBERS = []  # of the changes that the last run of setup.sh stopped at, for somebody to look at them


def step(text):
    print(f"== {text}", flush=True)


def require(condition, problem):
    if not condition:
        raise SystemExit(f"RELEASE INSTALL FAILED: {problem}")


def _git(*args, cwd=CHECKOUT, env=None):
    command = ["git", "-C", str(cwd), *(str(part) for part in args)]
    return subprocess.check_output(command, text=True, env={**os.environ, **(env or {})}).strip()


def _lab_guest():
    refused = (
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
        "NETOPS_NO_BACKUP",
        "RELEASE_URL",
    )
    if (
        Path("/var/lib/cloud/data/instance-id").read_text().strip() != "netops-24.04"
        or subprocess.check_output(["systemd-detect-virt"], text=True).strip() != "kvm"
        or getpass.getuser() != "netadmin"
        or s.ROOT != CHECKOUT
        or any(os.environ.get(name) for name in refused)
        or (
            shutil.which("docker")
            and subprocess.check_output(
                ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True
            ).strip()
            != "unix:///var/run/docker.sock"
        )
    ):
        raise SystemExit("Only for the disposable 24.04 lab guest of the release gate")


def setup(action, *, env=None, data=None, interrupt_at="", during=None, limit=4 * 3600):
    """Run the real setup.sh: (exit code, whether it was interrupted). Only its stage headers are shown.

    `interrupt_at`: part of a line it prints, such as a stage title; Ctrl-C a few seconds after it. `during`: called
    while it runs.
    """
    process = subprocess.Popen(
        ["sh", "setup.sh", action],
        cwd=s.ROOT,
        env={**os.environ, **(env or {})},
        stdin=subprocess.PIPE if data else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
        # A gate started in the background inherits an ignored SIGINT, and the installer would too.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    reached = threading.Event()
    NUMBERS.clear()

    def follow():
        for line in process.stdout:
            NUMBERS.extend(re.findall("^APPROVE=([0-9a-f]{64}) ", line))
            if line.startswith("GALAXY SOURCE BLOCKED "):
                print(line.rstrip(), flush=True)
            if STAGE.match(line):
                print(line.rstrip(), flush=True)
            if interrupt_at and interrupt_at in line:
                reached.set()

    reader = threading.Thread(target=follow, daemon=True)
    interrupted = False
    deadline = time.monotonic() + limit
    try:
        if data:
            process.stdin.write(data)
            process.stdin.close()
        reader.start()
        while process.poll() is None:
            require(time.monotonic() < deadline, f"setup.sh {action} did not finish")
            if interrupt_at and not interrupted and reached.wait(1):
                time.sleep(3)  # well inside the stage
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGINT)
                    interrupted = True
            if during:
                during()
            time.sleep(1)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    reader.join(60)
    return process.returncode, interrupted


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def kept_files(state):
    """{name: digest} of every login, key and service password kept under `state`; never a value."""
    found = {}
    for folder in ("foundation/admin", "oxidized/secrets", "netbox-secrets"):
        for path in sorted((state / folder).glob("*")):
            if path.is_file() and path.name not in VOLATILE and path.stat().st_size:
                found[f"{folder}/{path.name}"] = _digest(path.read_bytes())
    root = state / "foundation" / "caddy-root.crt"
    if root.is_file():
        found["foundation/caddy-root.crt"] = _digest(root.read_bytes())
    for line in (state / "foundation" / "compose.env").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if value and key not in MUTABLE and not key.startswith("#"):
            found[f"compose.env:{key}"] = _digest(value.encode())
    return found


def credentials():
    """The files, and what the secrets store holds for the platform."""
    found = kept_files(s.STATE)
    vault = s.Vault()
    for path in STORE:
        if value := vault.get(path):
            found[f"store:{path}"] = _digest(json.dumps(value, sort_keys=True).encode())
    return found


def lost(before, after):
    """What was there and is now gone or different."""
    return sorted(name for name, value in before.items() if after.get(name) != value)


def volumes():
    """{volume: when it was made} of this installation's data."""
    project = s.settings.get("COMPOSE_PROJECT_NAME")
    label = f"label=com.docker.compose.project={project}"
    names = s.run("docker", "volume", "ls", "-q", "--filter", label).split()
    require(names, "the installation has no data volumes")
    text = s.run("docker", "volume", "inspect", "--format", "{{.Name}} {{.CreatedAt}}", *names)
    return dict(line.split(" ", 1) for line in text.splitlines())


def identities():
    """({platform: account names} as each platform lists them, {NetBox account: its number of tokens})."""
    netbox = s.netbox()
    semaphore = s.Jobs().http
    vault = s.Vault()
    bao = json.loads(vault.bao("list", "-format=json", "auth/approle/role"))
    if "userpass/" in json.loads(vault.bao("auth", "list", "-format=json")):
        listed = json.loads(vault.bao("list", "-format=json", "auth/userpass/users"))
        bao += [f"userpass/{name}" for name in listed]
    users = netbox.call("GET", "users/users/?limit=100")["results"]
    found = {
        "Gitea": [user["login"] for user in s.gitea().call("GET", "/admin/users?limit=50")],
        "NetBox": [user["username"] for user in users],
        "Semaphore": [user["username"] for user in semaphore.call("GET", "/users")],
        "OpenBao": bao,
    }
    tokens = {}
    for token in netbox.call("GET", "users/tokens/?limit=1000")["results"]:
        name = token["user"]["username"]
        tokens[name] = tokens.get(name, 0) + 1
    return {platform: sorted(names) for platform, names in found.items()}, tokens


def check_accounts(found, reviewer=None):
    """Exactly the platform's own accounts, plus the two people this gate made in Gitea."""
    wanted = dict(ACCOUNTS)
    if reviewer:
        wanted["Gitea"] = sorted([*ACCOUNTS["Gitea"], reviewer, release_review.OPERATOR])
    wrong = {
        platform: sorted(set(found[platform]) ^ set(names))
        for platform, names in wanted.items()
        if found[platform] != names
    }
    require(not wrong, f"accounts missing or not intended: {wrong}")


def healthy(patience=300):
    """Every enabled service runs and is healthy, both timers are on, a runner takes jobs.

    Returns the running services.
    """
    deadline = time.monotonic() + patience
    while True:
        done = subprocess.run(
            ["sh", "automation/foundation.sh", "status"],
            cwd=s.ROOT,
            capture_output=True,
            text=True,
            timeout=600,
        )
        if done.returncode == 0:
            break
        # foundation.sh names the services that are missing or unhealthy; nothing secret.
        require(
            time.monotonic() < deadline,
            "services are missing or unhealthy: " + " ".join(done.stderr.split()[-20:]),
        )
        time.sleep(10)
    for timer in ("netops-upkeep.timer", "netops-settings.timer"):
        for question in ("is-enabled", "is-active"):
            on = subprocess.run(["systemctl", question, "--quiet", timer]).returncode == 0
            require(on, f"{timer}: {question} says no")
    require(
        any(runner["active"] for runner in s.Jobs().http.call("GET", "/runners")),
        "Semaphore has no active runner",
    )
    return sorted(s.compose("ps", "--status", "running", "--services").split())


def runner_root():
    """Owner, group and mode of the runner volume's root, where its account must still make private files."""
    root = "/var/lib/semaphore"
    probe = (
        'umask 077; d=$(mktemp -d "$1/.release-probe.XXXXXX") || exit; '
        """trap 'rm -rf "$d"' EXIT; : > "$d/file" && echo writable"""
    )
    # In a runner container of its own: one that waits for jobs ends with the next job.
    account = ("run", "--rm", "--no-deps", "-T", "--user", "semaphore", "--entrypoint")
    written = s.compose(*account, "sh", "runner", "-c", probe, "sh", root, check=False)
    require(
        written.strip() == "writable", f"the runner's account cannot create private files in {root}"
    )
    return s.compose(*account, "stat", "runner", "-c", "%u:%g %a", root).strip()


def cut_off(action, at, **more):
    """setup.sh, interrupted at this line and not finished."""
    code, interrupted = setup(action, interrupt_at=at, **more)
    require(interrupted and code != 0, f"{action} was not interrupted at: {at}")


def ways_back():
    """The backups made before an upgrade."""
    if not (upkeep.LOCAL / "config").exists():
        return []
    rows = json.loads(upkeep.restic("snapshots", "--json", "--tag", "pre-upgrade"))
    return sorted(row["id"] for row in rows)


def snapshot():
    """What an interruption, a repeat, a reboot, an upgrade or a rollback must not lose or add."""
    s.Vault.issued = ("", 0.0)  # a rollback replaces the store an earlier token came from
    require(not _git("status", "--porcelain"), "the checkout has uncommitted changes")
    services = healthy()
    accounts, tokens = identities()
    api = s.gitea()
    return {
        "credentials": credentials(),
        "identities": accounts,
        "tokens": tokens,
        "volumes": volumes(),
        "runner_root": runner_root(),
        "services": services,
        "head": _git("rev-parse", "HEAD"),
        "main": api.call("GET", f"/repos/{s.BLUEPRINT}/branches/main")["commit"]["id"],
        "pulls": len(api.call("GET", f"/repos/{s.BLUEPRINT}/pulls?state=open&limit=50") or []),
    }


def same(old, new, what, ignore=()):
    changed = [key for key in old if key not in ignore and old[key] != new[key]]
    if "credentials" in changed:
        names = set(lost(old["credentials"], new["credentials"])) | set(
            lost(new["credentials"], old["credentials"])
        )
        changed[changed.index("credentials")] = f"credentials ({', '.join(sorted(names))})"
    require(not changed, f"{what} changed: {', '.join(changed)}")


def tag(name):
    """Synthetic platform data, to tell which generation of the database is there."""
    s.netbox().call("POST", "extras/tags/", {"name": name, "slug": name})


def tags():
    return {row["slug"] for row in s.netbox().call("GET", "extras/tags/?limit=1000")["results"]}


def sign_ins():
    """Every web page answers over HTTPS with the platform's certificate; only right logins work."""
    client = requests.Session()
    client.trust_env = False
    client.verify = str(s.FOUNDATION / "caddy-root.crt")
    wrong = "wrong-" + secrets.token_hex(12)

    def expect(method, app, path, status, **kwargs):
        reply = client.request(method, s.web(app) + path, timeout=60, **kwargs)
        require(reply.status_code in status, f"{app} {path} answered {reply.status_code}")
        return reply

    expect("GET", "gitea", "/api/v1/user", {200}, auth=("bootstrap", s.stored("gitea-bootstrap")))
    expect("GET", "gitea", "/api/v1/user", {401}, auth=("bootstrap", wrong))

    provision = "/api/users/tokens/provision/"
    login = {"username": "admin", "write_enabled": False, "version": 2}
    right = login | {"password": s.stored("netbox-admin")}
    made = expect("POST", "netbox", provision, {201}, json=right)
    s.netbox().call("DELETE", f"users/tokens/{made.json()['id']}/")
    expect("POST", "netbox", provision, {400, 401, 403}, json=login | {"password": wrong})

    password = s.settings.get("SEMAPHORE_ADMIN_PW")
    for secret, status in ((wrong, 401), (password, 204)):
        body = {"auth": "admin", "password": secret}
        expect("POST", "semaphore", "/api/auth/login", {status}, json=body)
    user = expect("GET", "semaphore", "/api/user", {200}).json()
    require(user["username"] == "admin", "wrong Semaphore user")

    expect("GET", "openbao", "/v1/sys/health", {200})  # unsealed and active
    expect("GET", "netdisco", "/", {200})
    expect("GET", "health", "/", {200})


def before():
    require(
        not shutil.which("docker")
        and not any(
            os.path.lexists(path)
            for path in (
                "/var/lib/docker",
                "/var/run/docker.sock",
                "/etc/docker",
                Path.home() / ".docker",
            )
        ),
        "needs a new guest without Docker or inherited Docker state",
    )
    require(
        not s.STATE.exists()
        and not os.path.lexists(FIXTURE)
        and not _git("remote")
        and not _git("status", "--porcelain")
        and _git("symbolic-ref", "--short", "HEAD") == "main",
        "needs a fresh clean checkout on main, without a remote or an installation",
    )
    base = _git("rev-parse", "HEAD")

    step("Check the server")
    code = setup("check")[0]
    require(code == 0 and not s.STATE.exists(), "sh setup.sh check failed or changed something")

    step("Install, and interrupt it")
    cut_off("install", INTERRUPTS[0])
    require(not INSTALLED.exists(), "the installation says that it is complete")
    # The installer joined the Docker group in a child shell. Rejoin for the evidence reads too.
    require(shutil.which("docker"), "the installer did not install Docker")
    command = shlex.join([sys.executable, "-m", "lab.release_install", "resume", base])
    os.execlp("sg", "sg", "docker", "-c", command)


def _resume(base):
    require(re.fullmatch("[0-9a-f]{40}", base) and not INSTALLED.exists(), "invalid interrupted state")
    first = kept_files(s.STATE)
    for at in INTERRUPTS[1:]:
        cut_off("install", at)
        require(not INSTALLED.exists(), "the installation says that it is complete")
    kept, data = credentials(), volumes()
    require(not (gone := lost(first, kept)), f"continuing lost or replaced {gone}")
    missing = sorted(REQUIRED - kept.keys())
    require(not missing, f"not made before the interruption: {missing}")

    step("Resume")
    start = time.monotonic()
    code = setup("install")[0]
    require(code == 0 and INSTALLED.exists(), "the interrupted installation did not finish")
    resume_seconds = time.monotonic() - start
    found = snapshot()
    require(not (gone := lost(kept, found["credentials"])), f"resuming lost or replaced {gone}")
    require(not (gone := lost(data, found["volumes"])), f"resuming replaced data volumes {gone}")
    require(not ways_back(), "a first installation was backed up as if it were an upgrade")
    check_accounts(found["identities"])
    synced = found["head"] == found["main"] and not found["pulls"]
    require(synced, "the platform's Git is not this checkout")
    rule = s.gitea().call("GET", f"/repos/{s.BLUEPRINT}/branch_protections/main")
    require(
        rule["required_approvals"] >= 1 and not rule["enable_push"],
        "changes to the platform do not need an independent approval",
    )

    step("Repeat")
    start = time.monotonic()
    require(setup("install")[0] == 0, "running the installation again failed")
    repeat_seconds = time.monotonic() - start
    again = snapshot()
    same(found, again, "Repeating the installation")

    tag(TAG_BEFORE)
    s.save(NOTES, json.dumps({"boot": BOOT.read_text(), "base": base, "snapshot": again}))
    return {
        "phase": "before",
        "installed": True,
        "docker_installed": True,
        "interrupted": True,
        "resumed": True,
        "repeated": True,
        "services": len(again["services"]),
        "credentials": len(again["credentials"]),
        "volumes": len(again["volumes"]),
        "resume_seconds": round(resume_seconds, 1),
        "repeat_seconds": round(repeat_seconds, 1),
    }


def work_origin(base):
    """A synthetic company release repository over SSH on this guest, with the code as it was installed."""
    key, known, remote = FIXTURE / "key", FIXTURE / "known_hosts", FIXTURE / "work.git"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "netops-release-lab", "-f", str(key)],
        check=True,
    )
    host = Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().split()[:2]
    s.save(known, f"localhost {' '.join(host)}\n")
    public = key.with_suffix(".pub").read_text().strip()
    # This key may run Git and nothing else.
    forced = r'restrict,command="/usr/bin/git-shell -c \"$SSH_ORIGINAL_COMMAND\""'
    with (Path.home() / ".ssh" / "authorized_keys").open("a", encoding="utf-8") as authorized:
        authorized.write(f"\n{forced} {public}\n")
    env = {
        "RELEASE_URL": f"ssh://netadmin@localhost{remote}",
        "GIT_SSH_COMMAND": f"ssh -i {key} -o IdentitiesOnly=yes -o UserKnownHostsFile={known} "
        "-o StrictHostKeyChecking=yes -o BatchMode=yes",
    }
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    _git("remote", "add", "origin", env["RELEASE_URL"])
    _git("push", "-q", "origin", f"{base}:refs/heads/main", env=env)
    _git("config", "branch.main.remote", "origin")
    _git("config", "branch.main.merge", "refs/heads/main")
    return env, remote


def release(remote):
    """A newer release on the work repository's main, and unreleased work on a branch and a tag."""
    author = FIXTURE / "author"
    subprocess.run(["git", "clone", "-q", str(remote), str(author)], check=True)

    def commit(*args):
        identity = ("-c", "user.name=Lab release", "-c", "user.email=release@example.invalid")
        _git(*identity, "commit", "-q", *args, cwd=author)

    with (author / RELEASED).open("a", encoding="utf-8") as readme:
        readme.write(f"\n{MARKER}\n")
    commit("-am", "Synthetic release")
    released = _git("rev-parse", "HEAD", cwd=author)
    _git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=author)
    commit("--allow-empty", "-m", "Not released")
    _git("tag", "not-released", cwd=author)
    _git("push", "-q", "origin", "HEAD:refs/heads/unreleased", "refs/tags/not-released", cwd=author)
    return released, _git("rev-parse", "HEAD", cwd=author)


class Reviewer:
    """While setup.sh waits: approve its version pull request as somebody else, once its checks passed
    and the platform refused to merge it unapproved."""

    def __init__(self):
        self.approved, self.commits, self.next = {}, set(), 0.0

    def __call__(self):
        if time.monotonic() < self.next:
            return
        self.next = time.monotonic() + 10
        try:
            api = s.gitea()
            for pull in api.call("GET", f"/repos/{s.BLUEPRINT}/pulls?state=open&limit=50") or []:
                number, head = pull["number"], pull["head"]
                if (
                    head["ref"].startswith("version-")
                    and head["sha"] not in self.commits
                    and s.check_state(head["sha"]) == "success"
                ):
                    self._approve(api, number, head["sha"])
        except requests.RequestException:
            return  # the upgrade is restarting Gitea

    def _approve(self, api, number, commit):
        try:
            api.call("POST", f"/repos/{s.BLUEPRINT}/pulls/{number}/merge", {"Do": "merge"})
        except s.Stopped as refusal:
            if "approv" not in str(refusal).lower():
                return  # Gitea has not finished looking at it; ask again
        else:
            raise SystemExit("RELEASE INSTALL FAILED: a change merged without an independent approval")
        self.approved[number] = release_review.approve(s.BLUEPRINT, number, commit)
        self.commits.add(commit)


def contains(commit):
    command = ["git", "merge-base", "--is-ancestor", commit, "HEAD"]
    return subprocess.run(command, cwd=s.ROOT).returncode == 0


def released():
    return MARKER in (s.ROOT / RELEASED).read_text(encoding="utf-8")


def drift():
    """Change roles behind the platform's back: a Semaphore role, and a NetBox group nobody is in."""
    jobs = s.Jobs()
    project = jobs.project(access.READ)
    member = next(
        row for row in jobs.http.call("GET", f"/project/{project}/users") if row["username"] == "netbox"
    )
    jobs.http.call("PUT", f"/project/{project}/users/{member['id']}", {"role": "guest"})
    api = s.netbox()
    group = api.call("GET", "users/groups/?name=netops-privileged")["results"][0]["id"]
    reader = api.call("GET", "users/users/?username=netops-read")["results"][0]["id"]
    api.call("PATCH", f"users/users/{reader}/", {"groups": [group]})


def check_roles():
    """Semaphore's and NetBox's own lists against automation/access.yml, not the installer's word."""
    people = access.load(s.ROOT / "automation" / "access.yml")
    jobs = s.Jobs()
    for project, wanted in access.members(people).items():
        rows = jobs.http.call("GET", f"/project/{jobs.project(project)}/users")
        # The token's owner made the projects and stays their owner.
        found = {row["username"]: row["role"] for row in rows if row["username"] != "admin"}
        require(found == wanted, f"Semaphore project {project} differs from access.yml")
    api = s.netbox()
    for group, wanted in netbox_access.wanted_members(people).items():
        number = api.call("GET", f"users/groups/?name={group}")["results"][0]["id"]
        rows = api.call("GET", f"users/users/?group_id={number}&limit=100")["results"]
        require(
            {row["username"].lower() for row in rows} == wanted,
            f"NetBox group {group} differs from access.yml",
        )


def after():
    require(NOTES.is_file(), "run `before` in this guest first")
    notes = json.loads(NOTES.read_text(encoding="utf-8"))
    require(BOOT.read_text() != notes["boot"], "the guest was not rebooted since the installation")

    step("After the reboot")
    start = time.monotonic()
    healthy(900)
    recovery_seconds = time.monotonic() - start
    installed = snapshot()
    same(notes["snapshot"], installed, "The reboot")
    require(TAG_BEFORE in tags(), "the reboot lost platform data")
    sign_ins()

    step("Upgrade from the work repository, and leave it before anybody approved")
    env, remote = work_origin(notes["base"])
    new, unreleased = release(remote)
    marker = INSTALLED.read_text()
    release_review.operator()
    installed = snapshot()  # with the account of the person at the terminal
    cut_off("upgrade", WAITS, env=env)
    waiting = snapshot()
    same(installed, waiting, "A version nobody approved", ignore=("pulls",))
    require(not released() and not ways_back(), "a version nobody approved was installed")

    step("Approve it, go on, and stop half way")
    reviewer = Reviewer()
    start = time.monotonic()
    cut_off("upgrade", "Jobs", env=env, during=reviewer)
    require(reviewer.approved, "the upgrade did not wait for an independent approval")
    made = ways_back()
    require(len(made) == 1 and INSTALLED.read_text() == marker, "not exactly one backup to go back to")

    step("Go on again")
    require(setup("upgrade", env=env, during=reviewer)[0] == 0, "the upgrade did not finish")
    upgrade_seconds = time.monotonic() - start
    require(ways_back() == made, "repeating the upgrade replaced the backup to go back to")
    upgraded = snapshot()
    require(
        released()
        and contains(new)
        and INSTALLED.read_text() != marker
        and upgraded["head"] == upgraded["main"],
        "the new version is not installed",
    )
    command = ["git", "cat-file", "-e", unreleased]
    require(
        subprocess.run(command, cwd=s.ROOT, capture_output=True).returncode
        and not _git("tag", "--list", "not-released"),
        "the upgrade fetched more than the release branch",
    )
    api = s.gitea()
    for number, reviewed_by in reviewer.approved.items():
        pull = api.call("GET", f"/repos/{s.BLUEPRINT}/pulls/{number}")
        reviews = api.call("GET", f"/repos/{s.BLUEPRINT}/pulls/{number}/reviews")
        require(
            pull["merged"]
            and reviewed_by not in (pull["user"]["login"], release_review.OPERATOR)
            and any(r["state"] == "APPROVED" and r["user"]["login"] == reviewed_by for r in reviews),
            f"pull request {number} was not merged with an independent approval",
        )
    (reviewed_by,) = set(reviewer.approved.values())
    check_accounts(upgraded["identities"], reviewed_by)
    same(installed, upgraded, "The upgrade", ignore=("identities", "head", "main"))
    require(TAG_BEFORE in tags(), "the upgrade lost platform data")
    sign_ins()

    step("Rollback to the backup taken before the upgrade, interrupted when the present data is gone")
    tag(TAG_AFTER)
    start = time.monotonic()
    cut_off("rollback", "Loading the databases", data="yes\n")
    require(upkeep.unfinished(), "nothing says how the rollback goes on")
    require(setup("install")[0] != 0, "an installation started in the middle of the rollback")
    require(setup("rollback", data="yes\n")[0] == 0, "the rollback did not finish")
    require(not upkeep.unfinished(), "the rollback says that it is not finished")
    rollback_seconds = time.monotonic() - start
    restored = snapshot()
    require(not released() and not contains(new), "the rollback kept the new version")
    present = tags()
    require(TAG_BEFORE in present and TAG_AFTER not in present, "the rollback restored the wrong data")
    # Volumes are made again from the backup. That was made once the version was approved: the reviewer is in it, and the
    # pull request, which is open again.
    same(installed, restored, "The rollback", ignore=("volumes", "identities", "pulls"))
    require(restored["volumes"].keys() == installed["volumes"].keys(), "the rollback lost data volumes")
    check_accounts(restored["identities"], reviewed_by)
    require(restored["pulls"] == waiting["pulls"], "the rollback lost the approved pull request")
    sign_ins()

    step("Roles changed behind the platform's back are reconciled")
    drift()
    seen = []
    # Each platform is shown by itself; whoever runs it says yes to exactly that.
    while (code := setup("access", env={"APPROVE": ",".join(seen)})[0]) and set(NUMBERS) - set(seen):
        seen += NUMBERS
    require(seen, "roles that somebody changed were changed back without showing them")
    require(code == 0, "sh setup.sh access failed")
    check_roles()
    check_accounts(snapshot()["identities"], reviewed_by)

    return {
        "phase": "after",
        "rebooted": True,
        "upgraded": True,
        "rollback": True,
        "roles_reconciled": True,
        "services": len(restored["services"]),
        "credentials": len(restored["credentials"]),
        "independent_approvals": len(reviewer.approved),
        "recovery_seconds": round(recovery_seconds, 1),
        "upgrade_seconds": round(upgrade_seconds, 1),
        "rollback_seconds": round(rollback_seconds, 1),
    }


def main():
    phases = {"before": before, "after": after}
    if len(sys.argv) == 3 and sys.argv[1] == "resume":
        phases = {"resume": lambda: _resume(sys.argv[2])}
    elif len(sys.argv) != 2 or sys.argv[1] not in phases:
        raise SystemExit("usage: python -m lab.release_install before|after")
    _lab_guest()
    try:
        result = phases[sys.argv[1]]()
    except s.Stopped as problem:
        # Only the first line: the rest is raw command output (state/setup.log).
        raise SystemExit(f"RELEASE INSTALL FAILED: {str(problem).splitlines()[0]}") from None
    except Exception as problem:
        frames = traceback.extract_tb(problem.__traceback__)
        line = next((f.lineno for f in reversed(frames) if f.filename == __file__), 0)
        raise SystemExit(f"RELEASE INSTALL FAILED: {type(problem).__name__} at line {line}") from None
    publish(result)
    print("RELEASE INSTALL PASSED", json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
