"""The platform's own services as seen from the host: Compose, OpenBao, Gitea, NetBox and Semaphore.

Everything goes to 127.0.0.1 or through `docker compose exec`, with the logins install.py keeps in
state/foundation/admin (readable by the installing user only).
"""

import base64
import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "state"
FOUNDATION = STATE / "foundation"
ADMIN = FOUNDATION / "admin"
LOG = STATE / "setup.log"
BLUEPRINT = "network/blueprint"
PROPOSERS = (
    STATE / "proposers.json"
)  # {who is signed in on this server: that person's account in Gitea}
WORKFLOW = "validate.yml"  # in .gitea/workflows: what has to pass before a merge
# Setup's own accounts in Gitea. What one of them approves, nobody has looked at.
SERVICES = ("bootstrap", "semaphore", "netops-observer", "netops-proposer", "netops-flows")


class Stopped(RuntimeError):
    """A problem the operator can act on; the text is shown as it is."""


class Waiting(Stopped):
    """Nothing is wrong: a merge waits, mostly for somebody's approval, and a later run completes it."""


def save(path, text, mode=0o600):
    """Write a private file in place: some are bind-mounted into containers and must keep their inode."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", newline="\n"
    ) as out:
        out.write(text)
    path.chmod(mode)


def replace(path, text):
    """Write a private file anew. A crash, a full disk or a power cut leaves the old one or the new one, never half."""
    new = path.with_suffix(".tmp")
    save(new, text)

    def sync(path):
        handle = os.open(path, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)

    sync(new)
    os.replace(new, path)
    sync(path.parent)


def stored(name):
    """A generated login kept in state/foundation/admin, or ""."""
    path = ADMIN / name
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def password(name):
    if not stored(name):
        save(ADMIN / name, secrets.token_urlsafe(28) + "\n")
    return stored(name)


def run(*command, data=None, source=None, output=None, env=None, check=True, timeout=1800, cwd=None):
    """Output of a command. A failure is logged and shown with its last lines; `data` and `env` never are.

    For binary data: `source` is an open file to read from, `output` a path to write to.
    """
    with open(output, "wb") if output else nullcontext(subprocess.PIPE) as out:
        done = subprocess.run(
            [str(part) for part in command],
            cwd=cwd or ROOT,
            **({"stdin": source} if source else {"input": data}),
            text=True,
            stdout=out,
            stderr=subprocess.PIPE,
            env={**os.environ, **(env or {})},
            timeout=timeout,
        )
    if check and done.returncode:
        text = ((done.stdout or "") + done.stderr).strip()
        with LOG.open("a", encoding="utf-8") as log:
            log.write(f"\n$ {' '.join(str(part) for part in command[:6])}\n{text}\n")
        raise Stopped(
            f"{Path(str(command[0])).name} {' '.join(str(p) for p in command[1:4])} failed:\n"
            + "\n".join(text.splitlines()[-12:])
        )
    return done.stdout


def script(name, *args, **kwargs):
    return run("sh", f"automation/{name}", *args, **kwargs)


def in_use():
    """An installation that was completed once. An older one never noted it, but somebody answered its onboarding."""
    return (STATE / "installed").exists() or (STATE / "onboarding.json").exists()


asks = True  # whether somebody can be asked here. Not in the screens of the onboarding: they have the terminal


def terminal():
    return asks and sys.stdin.isatty() and sys.stdout.isatty()


def agreed(what, changes):
    """What is there already changes only after somebody saw it. Stopped when nobody can be asked, or on a no.

    `changes`: a line for each. APPROVE carries the yes to exactly these lines for a run without a terminal."""
    text = "\n".join(f"  {line}" for line in changes)
    digest = sha256(f"{what}\n{text}".encode()).hexdigest()
    if digest in os.environ.get("APPROVE", "").split(","):
        return
    said = f"{what}: not everything is as in Git. This would be changed (what is there now -> what Git says):\n{text}"
    keep = "To keep what is there, bring it into Git by pull request first (gitops/README.md)."
    if terminal():
        print(f"\n{said}\n{keep}", flush=True)
        if input("Change it? [y/N] ").strip().lower() in ("y", "yes"):
            return
        raise Stopped(f"{what}: left as it is, and so was what comes after it. {keep}")
    raise Stopped(
        f"{said}\n{keep}\nTo change it, look at the lines above and then give the command with their number in front, after a "
        f"comma if there is one already:\nAPPROVE={digest} sh setup.sh {'apply' if in_use() else 'install'}"
    )


def _plain(value):
    """A value as NetBox and Gitea take it, from what they show."""
    if isinstance(value, dict):
        return value["id"] if "id" in value else value.get("value", value)
    if isinstance(value, list):
        return sorted((_plain(item) for item in value), key=str)
    return value


def _overwrites(before, after):
    """The fields that have another value now. Filling an empty one takes nothing away."""
    found = []
    for key, value in sorted(after.items()):
        old, new = _plain(before.get(key)), _plain(value)
        if old in (None, "", [], {}, new):
            continue
        if isinstance(old, list) and isinstance(new, list) and len(old) > 9:
            gone, come = (
                [str(item) for item in one if item not in other]
                for one, other in ((old, new), (new, old))
            )
            found.append(
                " ".join([key, *(f"-{item}" for item in gone), *(f"+{item}" for item in come)])
            )
        else:
            found.append(
                f"{key} {json.dumps(old, sort_keys=True)} -> {json.dumps(new, sort_keys=True)}"
            )
    return found


def overwritten(plan):
    """What a plan of one of the scripts changes or removes that is there already, a line for each; what it only adds is
    not among it."""
    found, block = [], []
    for line in plan.splitlines():
        method, _, rest = line.partition(" ")
        if method in ("PATCH", "PUT", "DELETE") and rest:
            path, _, body = rest.partition(" ")
            api = gitea() if path.startswith("/repos/") else netbox()
            live = api.call("GET", path)
            name = next((live[key] for key in ("name", "username", "rule_name") if live.get(key)), "")
            what = f"{path} {name}".strip()
            if method == "DELETE":
                found.append(f"{what}: removed")
            elif fields := _overwrites(live, json.loads(body)):
                found.append(f"{what}: {'; '.join(fields)}")
        # OpenTofu: a block for each object, from "# NAME will be ..." to its closing brace.
        elif line.startswith("  # ") and re.search(r"(will|must) be (?!created)", line):
            block = [line.strip()]
        elif block:
            # Of an object that goes, its name says enough.
            if (
                not block[0].endswith("destroyed")
                and re.match(r"\s+(~|-|\+|-/\+|\+/-) ", line)
                and not re.match(r"  \S+ resource ", line)
                and not re.search(r' = (?:""|null) -> ', line)  # an empty field gets a value
            ):
                block.append(line.strip())
            if line == "    }":
                # What only opens a group says nothing by itself.
                if "updated in-place" not in block[0] or any(
                    not row.endswith(("{", "[", "(")) for row in block[1:]
                ):
                    found.append("\n    ".join(block))
                block = []
    return found


def reviewed(name, agree=agreed):
    """One of the plan/apply scripts: applies exactly the plan it just made. On a server that is in use somebody sees first
    what of the things that are there it changes."""
    plan = script(name, "plan")
    for line in plan.splitlines():
        if line.lower().startswith("plan sha256: "):
            if in_use() and (changes := overwritten(plan)):
                agree(PLANS[name], changes)
            return plan + script(name, "apply", line.split(": ", 1)[1].strip())
    return plan


PLANS = {
    "semaphore-objects.sh": "Semaphore",
    "gitea-objects.sh": "The branch protection and teams in Gitea",
    "netbox-access.sh": "Who may do what in NetBox",
    "standards-objects.sh": "The configuration standard in NetBox",
}


class Settings:
    """state/foundation/compose.env: the only copy of the passwords between the services."""

    path = FOUNDATION / "compose.env"
    folder = None  # the checkout whose deploy/compose goes with it; None: this one

    def get(self, key):
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1]
        return ""

    @contextmanager
    def alone(self):
        """One writer at a time: the onboarding, the timers and automation/foundation.sh, which takes the same lock."""
        import fcntl

        with open(self.path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def set(self, **values):
        """True when something changed."""
        with self.alone():
            lines = self.path.read_text(encoding="utf-8").splitlines()
            if not any(lines):
                raise Stopped(f"{self.path} is empty: restore it from the backup of this server")
            old = list(lines)
            for key, value in values.items():
                if "\n" in value:
                    raise ValueError(f"{key} must be one line")
                row = f"{key}={value}"
                at = next((i for i, line in enumerate(lines) if line.startswith(key + "=")), None)
                if at is None:
                    lines.append(row)
                else:
                    lines[at] = row
            if lines != old:
                replace(self.path, "\n".join(lines) + "\n")
            return lines != old


settings = Settings()
PORTS = {
    "netbox": 8001,
    "gitea": 8002,
    "semaphore": 8003,
    "netdisco": 8004,
    "openbao": 8005,
    "health": 8006,
    "flows": 8007,
}


def web(app):
    """The address people open a web page by."""
    host = settings.get("PUBLIC_NAME") or settings.get("EDGE_LAN_ADDRESS")
    return f"https://{host}:{PORTS[app]}" if host else f"https://{app}.netops.internal:8443"


def compose(*args, **kwargs):
    return run(
        *("docker", "compose", "-p", settings.get("COMPOSE_PROJECT_NAME")),
        *("--env-file", "state/foundation/compose.env", "-f", "deploy/compose/compose.yaml"),
        *args,
        cwd=settings.folder,
        **kwargs,
    )


def inside(service, *command, env=None, user=None, **kwargs):
    """Run a command in a running service; `env` values travel by environment, never on the command line."""
    flags = [part for key in env or {} for part in ("-e", key)] + (["--user", user] if user else [])
    return compose("exec", "-T", *flags, service, *command, env=env, **kwargs)


def sql(database, query):
    text = inside("postgres", "psql", "-U", "postgres", "-d", database, "-AtF", "\t", "-c", query)
    return [line.split("\t") for line in text.splitlines()]


class Vault:
    """OpenBao, as an administrator for one hour at a time.

    The store unlocks itself at start (deploy/compose/openbao/config.hcl). What this server keeps is the recovery key,
    which makes administrator tokens and only works inside the container. No administrator token is ever stored.
    """

    file = ADMIN / "openbao-recovery.json"
    issued = ("", 0.0)  # this process's token and when to stop using it

    @classmethod
    def end(cls):
        """The administrator token of this process, once nothing needs it any more. If that fails, it ends within the hour."""
        (value, _), cls.issued = cls.issued, ("", 0.0)
        if value:
            try:
                cls._as(value, "token", "revoke", "-self", check=False)
            except (Stopped, OSError, subprocess.TimeoutExpired):
                pass

    def token(self):
        value, until = Vault.issued
        if time.monotonic() > until:
            value = self._new_token()
            Vault.issued = (value, time.monotonic() + 3000)
        return value

    def _new_token(self):
        import fcntl

        if not self.file.is_file():
            raise Stopped(f"{self.file} is missing: restore it from the backup of this server")
        self.ready()
        with open(ADMIN / "openbao.lock", "w") as lock:  # one attempt at a time is all OpenBao keeps
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._recovery("delete", "attempt")
            attempt = self._recovery("write", "attempt", {})
            for key in json.loads(self.file.read_text())["keys"]:
                answer = self._recovery("write", "update", {"key": key, "nonce": attempt["nonce"]})
                if answer["complete"]:
                    break
        sealed = base64.b64decode(answer["encoded_token"] + "==")
        root = bytes(a ^ b for a, b in zip(sealed, attempt["otp"].encode(), strict=True)).decode()
        value = self._as(
            root, "token", "create", "-policy=root", "-ttl=1h", "-orphan", "-field=token"
        ).strip()
        self._as(root, "token", "revoke", "-self")
        return value

    @staticmethod
    def _recovery(verb, step, body=None):
        command = ("openbao", "bao", verb, "-address=http://127.0.0.1:8210")
        path = f"sys/generate-root/{step}"
        if body is None:
            return inside(*command, path, check=False)
        return json.loads(inside(*command, "-format=json", path, "-", data=json.dumps(body)))["data"]

    @staticmethod
    def _as(token, *args, data="", check=True):
        return inside("openbao", "bao", *args, env={"BAO_TOKEN": token}, data=data, check=check)

    def add_administrator(self, name, secret):
        """A person's account that may do everything, or a new password for it; tried before saying it works."""
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise Stopped("Enter a name of letters, digits, dots and dashes")
        if len(secret) < 14:
            raise Stopped("Choose a password of 14 characters or more")
        if "userpass/" not in json.loads(self.bao("auth", "list", "-format=json")):
            self.bao("auth", "enable", "userpass")
        body = {
            "password": secret,
            "token_policies": "netops-admin",
            "token_ttl": "1h",
            "token_max_ttl": "8h",
        }
        self.bao("write", f"auth/userpass/users/{name}", "-", data=json.dumps(body))
        return self.sign_in(name, secret)

    @staticmethod
    def sign_in(name, secret):
        """A token of this account, or Stopped."""
        token = inside(
            *("openbao", "bao", "write", "-field=token", f"auth/userpass/login/{name}", "password=-"),
            data=secret,
            check=False,
        ).strip()
        if not token:
            raise Stopped("OpenBao refused the name or password")
        return token

    def status(self):
        return json.loads(inside("openbao", "bao", "status", "-format=json", check=False) or "{}")

    def ready(self):
        """Wait until the store serves requests: a few seconds after every start."""
        health = ("openbao", "wget", "-q", "-O", "-", "http://127.0.0.1:8200/v1/sys/health")
        for _ in range(30):
            if inside(*health, check=False).strip():  # answers 200 only when unlocked and active
                return
            time.sleep(2)
        if self.status().get("sealed"):
            raise Stopped(
                "The secrets store is locked. If an administrator locked it on purpose, find out why first. To open it: "
                "docker compose restart openbao, or restart this server. If it stays locked, OPENBAO_SEAL_KEY in "
                f"{settings.path} is not the one this store was made with: restore that file."
            )
        raise Stopped("The secrets store does not answer: docker compose logs openbao")

    def bao(self, *args, data=None):
        return self._as(self.token(), *args, data=data or "")

    def initialize(self):
        """Create the store once. The first administrator token is replaced by the recovery key at once.

        The key is made only once. Until it is here it stays in the container's memory, so a run that was cut off in
        between goes on with it.
        """
        made = "/tmp/init.json"
        if not self.status().get("initialized"):
            if self.file.exists():
                raise Stopped(
                    "The data of the secrets store is gone. Restore it; do not start a new one."
                )
            init = "bao operator init -recovery-shares=1 -recovery-threshold=1 -format=json"
            inside("openbao", "sh", "-c", f"umask 077; {init} > {made}")
        self.ready()
        if left := inside("openbao", "cat", made, check=False):
            left = json.loads(left)
            if not self.file.exists():
                save(self.file, json.dumps({"keys": left["recovery_keys_b64"]}) + "\n")
            if self._as(left["root_token"], "token", "lookup", check=False):  # not revoked yet
                self._as(left["root_token"], "token", "revoke", "-self")
            inside("openbao", "rm", made)

    def put(self, path, **fields):
        self.bao("kv", "put", "-mount=netops", path, "-", data=json.dumps(fields))

    def stored_at(self, path):
        """When the present value was stored (ISO time), or ""."""
        data = self._kv("kv", "metadata", "get", "-mount=netops", "-format=json", path)
        if not data:
            return ""
        return data["versions"][str(data["current_version"])]["created_time"]

    def get(self, path):
        """The stored fields, or {}."""
        return self._kv("kv", "get", "-mount=netops", "-format=json", path).get("data") or {}

    def _kv(self, *args):
        """What is stored, or {} when OpenBao says that nothing is. No answer is not the same as nothing: whoever took it for
        that would write over what is there."""
        text = inside(
            *("openbao", "sh", "-c", 'bao "$@" 2>&1', "sh", *args),
            env={"BAO_TOKEN": self.token()},
            check=False,
        ).strip()
        if text.startswith("{"):
            return json.loads(text)["data"]
        if text.startswith("No value found at "):
            return {}
        last = (text.splitlines() or ["no answer"])[-1]
        raise Stopped(f"OpenBao did not say what is stored at {args[-1]}: {last}")


class Http:
    """JSON over loopback; never through a company proxy."""

    def __init__(self, base, authorization=None, name="service"):
        self.base, self.name = base, name
        self.session = requests.Session()
        self.session.trust_env = False
        if authorization:
            self.session.headers["Authorization"] = authorization

    def call(self, method, path, body=None, missing=False):
        reply = self.session.request(method, self.base + path, json=body, timeout=60)
        if missing and reply.status_code == 404:
            return None
        if not 200 <= reply.status_code < 300:
            raise Stopped(
                f"{self.name}: {method} {path} answered {reply.status_code}: {reply.text[:300]}"
            )
        return reply.json() if reply.content else None


def netbox():
    token = stored("netbox-token")
    return Http("http://127.0.0.1:8081/api/", "Bearer " + token if token else None, "NetBox")


def gitea():
    return Http("http://127.0.0.1:3000/api/v1", "token " + stored("gitea-token-admin"), "Gitea")


class Jobs:
    """Semaphore: start a job as its schedule would and read what it printed."""

    def __init__(self):
        self.http = Http(
            "http://127.0.0.1:3001/api", "Bearer " + stored("semaphore-token"), "Semaphore"
        )

    def project(self, name):
        return next(p["id"] for p in self.http.call("GET", "/projects") if p["name"] == name)

    def set_git_login(self, project, git_password):
        """OpenTofu never holds this or the next one: the login the project clones with."""
        base = f"/project/{self.project(project)}"
        key = next(k for k in self.http.call("GET", base + "/keys") if k["name"] == "gitea read token")
        self.http.call(
            "PUT",
            f"{base}/keys/{key['id']}",
            {
                **{k: key[k] for k in ("id", "name", "type", "project_id")},
                "override_secret": True,
                "login_password": {"login": "semaphore", "password": git_password},
            },
        )

    def set_secret(self, project, secret_id):
        """The project's OpenBao login (BAO_SECRET_ID)."""
        base = f"/project/{self.project(project)}"
        group = next(e for e in self.http.call("GET", base + "/environment") if e["name"] == "openbao")
        group = self.http.call("GET", f"{base}/environment/{group['id']}")
        secret = next(s for s in group["secrets"] if s["name"] == "BAO_SECRET_ID")
        self.http.call(
            "PUT",
            f"{base}/environment/{group['id']}",
            {**group, "secrets": [{**secret, "secret": secret_id, "operation": "update"}]},
        )

    def run(self, project, job, timeout=1200, **answers):
        """The job's output lines; Stopped with its last lines when it fails."""
        base = f"/project/{self.project(project)}"
        template = next(t["id"] for t in self.http.call("GET", base + "/templates") if t["name"] == job)
        body = {"template_id": template, "message": "onboarding"}
        if answers:
            body["environment"] = json.dumps(answers)
        task = self.http.call("POST", base + "/tasks", body)["id"]
        deadline = time.monotonic() + timeout
        while True:
            status = self.http.call("GET", f"{base}/tasks/{task}")["status"]
            if status in ("success", "error", "stopped"):
                break
            if time.monotonic() > deadline:
                raise Stopped(
                    f"job {job} is still running after {timeout // 60} minutes; see Semaphore"
                )
            time.sleep(2)
        for _ in range(10):  # the last lines are written a moment after the task has finished
            lines = [
                row["output"] for row in self.http.call("GET", f"{base}/tasks/{task}/output") or []
            ]
            if any("PLAY RECAP" in line for line in lines):
                break
            time.sleep(1)
        if status != "success":
            raise Stopped(f"job {job} failed:\n" + "\n".join(lines[-15:]))
        return lines


def git(*args, **kwargs):
    """git in this checkout, signed in to the platform's Gitea."""
    auth = base64.b64encode(f"bootstrap:{stored('gitea-token-admin')}".encode()).decode()
    env = {
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": "http.http://127.0.0.1:3000/.extraHeader",
        "GIT_CONFIG_VALUE_0": "Authorization: Basic " + auth,
        "GIT_CONFIG_KEY_1": "user.name",
        "GIT_CONFIG_VALUE_1": "NetOps setup",
        "GIT_CONFIG_KEY_2": "user.email",
        "GIT_CONFIG_VALUE_2": "setup@netops.internal",
    }
    return run("git", *args, env=env, **kwargs)


GITEA_REPO = f"http://127.0.0.1:3000/{BLUEPRINT}.git"


def _signed_in():
    return os.environ.get("SUDO_USER") or getpass.getuser()


def proposer():
    """The Gitea account of whoever is signed in on this server, as that person gave it last; "" when never."""
    known = json.loads(PROPOSERS.read_text(encoding="utf-8")) if PROPOSERS.exists() else {}
    return known.get(_signed_in(), "")


def set_proposer(name):
    """Gitea only sees the setup account behind a proposal made here. Whose it is decides who cannot approve it, so the name
    has to be one Gitea knows, and a person's."""
    name = name.strip()
    found = gitea().call("GET", f"/users/{quote(name, safe='')}", missing=True) if name else None
    if not found or found["login"].lower() in SERVICES:
        raise Stopped(
            f"Give the name of your own account in Gitea; {name or 'nothing'} is none of a person. What you start here, "
            "somebody else has to approve. docs/start.md (Install) shows how to make an account"
        )
    known = json.loads(PROPOSERS.read_text(encoding="utf-8")) if PROPOSERS.exists() else {}
    save(PROPOSERS, json.dumps(known | {_signed_in(): found["login"]}, indent=2) + "\n")
    return found["login"]


def nobody_listed():
    """What to say while automation/access.yml lists nobody, as on a new installation; "" afterwards."""
    if _people():
        return ""
    return (
        "Nobody is listed in automation/access.yml yet, so the platform cannot tell whose an account is. Give your own; a second "
        "person has to approve, and until people are listed only you two make sure of that."
    )


_answered = ""  # one command can make several proposals, and one answer is enough for them


def ask_proposer():
    """The same, asked in the terminal: several people may share one login of this server. Never for a screen."""
    global _answered
    if _answered:
        return _answered
    known = proposer()
    if not terminal():
        if not known:
            raise Stopped(
                "Nobody can tell who starts this proposal, and so who may not approve it. Give the command in a terminal once: "
                "it asks for your account in Gitea"
            )
        return known
    print("This becomes a proposal, which somebody else than you has to approve in Gitea.", flush=True)
    if said := nobody_listed():
        print(said, flush=True)
    given = input(f"Your own account in Gitea{f' [{known}]' if known else ''}: ").strip()
    _answered = set_proposer(given or known)
    return _answered


def _who():
    """Who made a proposal here. `starters` reads the last line."""
    if not (account := proposer()):
        raise Stopped("Nothing was proposed: nobody said whose account in Gitea this is for")
    return f"By {_signed_in()} on {os.uname().nodename}\n\nStarted by: {account}"


def publish(*args, **kwargs):
    """See yours.publish."""
    from .yours import publish as put

    return put(*args, **kwargs)


def check_state(commit, event="pull_request"):
    """What the checks of a commit came to: pending, success, failure. This asks for the run itself: a status with the name
    of the check can be posted by anybody who may write to the repository."""
    path = f"/repos/{BLUEPRINT}/actions/runs?head_sha={commit}&event={event}&limit=50"
    rows = (gitea().call("GET", path, missing=True) or {}).get("workflow_runs") or []
    ours = [row for row in rows if row["path"].split("@")[0] == WORKFLOW]
    last = max(ours, key=lambda row: row["id"], default={"status": "queued"})
    if last["status"] != "completed":
        return "pending"
    return "success" if last["conclusion"] == "success" else "failure"


def merge(branch, commit, title, say=lambda text: None, timeout=1500, guard=None):
    """Pull request for a commit just pushed to a branch, its checks, merge; then this checkout follows. `guard`: see finish."""
    finish(checked(branch, commit, title, say, timeout), say, timeout, guard)


def checked(branch, commit, title, say=lambda text: None, timeout=1500):
    """The number of a pull request in network/blueprint whose checks have passed."""
    api, repo = gitea(), f"/repos/{BLUEPRINT}"
    # A run that was interrupted left its pull request open.
    opened = api.call("GET", f"{repo}/pulls?state=open&limit=50") or []
    pull = next(
        (p for p in opened if p["head"]["ref"] == branch and p["base"]["ref"] == "main"), None
    ) or new_pull(
        lambda method, path, body: api.call(method, repo + path, body),
        {"head": branch, "base": "main", "title": title},
        commit,
    )
    say(f"Pull request {pull['number']} is open, waiting for its checks")
    wait_for_checks(pull["head"]["sha"], f"pull request {pull['number']}", timeout=timeout)
    return pull["number"]


def new_pull(call, body, commit):
    """Open a pull request for a commit just pushed. Gitea notes who pushes to an open one, and so who may not approve it; what
    somebody put on the branch a moment earlier would be in nobody's name. That one is closed again, for good: see _history."""
    pull = call("POST", "/pulls", body)
    if pull["head"]["sha"] != commit:
        call("PATCH", f"/pulls/{pull['number']}", {"state": "closed"})
        raise Stopped(
            f"Somebody changed the branch {body['head']} while it was being proposed, so pull request {pull['number']} was "
            "closed again. Who it was is under Activity in Gitea. Then give the command again"
        )
    return pull


def wait_for_checks(commit, what, event="pull_request", timeout=1500):
    deadline = time.monotonic() + timeout
    while (state := check_state(commit, event)) == "pending":
        if time.monotonic() >= deadline:
            raise Waiting(f"The checks of {what} still run. Run this again afterwards.")
        time.sleep(5)
    if state != "success":
        raise Stopped(
            f"The checks of {what} failed; open it in Gitea to see why. If a restart of this server cut them off, "
            "run them again there: Actions > the run > Re-run all jobs"
        )


def open_pull(call, number):
    """(head, whose it is, reviews oldest first) of an open pull request in Gitea or on GitHub; None when merged already.

    `call(method, path)` answers for one repository.
    """
    pull = call("GET", f"/pulls/{number}")
    if pull.get("merged"):
        return None
    if pull["state"] != "open":
        raise Stopped(f"Pull request {number} was closed without being merged")
    if pull["base"]["ref"] != "main":
        raise Stopped(f"Pull request {number} goes into {pull['base']['ref']}, not into main")
    reviews, page = [], 1
    while True:
        rows = call("GET", f"/pulls/{number}/reviews?limit=50&per_page=50&page={page}") or []
        reviews += [row for row in rows if row["user"]]
        if len(rows) < 50:
            return pull["head"]["sha"], [pull["user"]["login"], *starters(call, number)], reviews
        page += 1


STARTED = re.compile(r"^Started by: ([^@\s]\S*)", re.M)


def starters(call, number):
    """Who asked for a pull request that an account of the platform made for them. It is read from the commits
    (apps/automation/netops/branches.py): changing one makes a new head, which needs a new approval. Gitea keeps of an Okta
    name what is before the @, so that is what counts."""
    names, page = set(), 1
    while True:
        rows = call("GET", f"/pulls/{number}/commits?limit=50&per_page=50&page={page}") or []
        for row in rows:
            names.update(name.split("@")[0] for name in STARTED.findall(row["commit"]["message"]))
        if len(rows) < 50:
            return sorted(names)
        page += 1


def _history(call, number):
    """(who pushed to a pull request, when somebody last changed its target or None).

    From Gitea's table: its API takes comments on single lines out of a page after counting them, so a short or empty page
    need not be the last one. 2 is a close, 25 a change of the target, 29 a push."""
    pull = int(call("GET", f"/pulls/{number}")["id"])
    rows = sql(
        "gitea",
        "SELECT c.type, coalesce(u.name, ''), c.created_unix FROM comment c JOIN pull_request p USING (issue_id) "
        f'LEFT JOIN "user" u ON u.id = c.poster_id WHERE p.id = {pull} AND c.type IN (2, 25, 29)',
    )
    if any(kind == "2" and name in SERVICES for kind, name, _ in rows):
        raise Stopped(
            "The platform closed this pull request, because somebody had pushed to its branch before it was open; open a new one"
        )
    changed = [int(when) for kind, _, when in rows if kind == "25"]
    pushed = {name for kind, name, _ in rows if kind == "29" and name}
    return sorted(pushed), datetime.fromtimestamp(max(changed), UTC) if changed else None


def another_person(authors, login):
    """Whether an account belongs to none of the people whose change it is: their second account approves nothing of theirs."""
    from tools import access

    people = _people()
    mine = access.whose(people, login)
    return all(mine.isdisjoint(access.whose(people, author)) for author in authors)


def _people():
    """automation/access.yml says who has which accounts, as it is merged here and never as a proposal would have it."""
    import yaml

    from tools import access

    path = ROOT / "automation" / "access.yml"
    try:
        return access.load(path)["people"] if path.exists() else {}
    except (ValueError, yaml.YAMLError) as problem:
        raise Stopped(
            f"Nothing is merged until automation/access.yml on this server is corrected:\n{problem}"
        ) from None


def gitea_approved(call, number):
    """The head of a pull request when somebody but its author, whoever started it or pushed to it approved exactly that
    commit, "" while nobody has, None when it is merged already. Both accounts of one person are one: see another_person.

    An approval from before a change of the target does not count: against another branch the reviewer saw other changes.
    Gitea keeps it."""
    if (pull := open_pull(call, number)) is None:
        return None
    head, authors, reviews = pull
    pushed, changed = _history(call, number)
    approved = any(
        row["state"] == "APPROVED"
        and row["official"]  # by somebody who may write to the repository
        and not row["stale"]
        and not row["dismissed"]
        and row["commit_id"] == head
        and another_person([*authors, *pushed], row["user"]["login"])
        and row["user"]["login"] not in SERVICES
        and (changed is None or datetime.fromisoformat(row["submitted_at"]) > changed)
        for row in reviews
    )
    return head if approved else ""


def merge_reviewed(approved, merge_head, later, what, say, timeout):
    """Merge once somebody but the author approved exactly the commit that is merged; Waiting after `timeout` seconds.

    `approved()`: see gitea_approved. `merge_head(head)` must make the server refuse any other head. `later`: what a
    refusal says when trying again can help, for example because the server asks for more approvals than one.
    """
    deadline, told = time.monotonic() + timeout, False
    while (head := approved()) is not None:
        refused = ""
        if head:
            try:
                merge_head(head)
                return
            except Stopped as problem:
                # The timer waits for the same approval and can be faster; what is said then differs.
                if approved() is None:
                    return
                if not re.search(later, str(problem), re.I):
                    raise
                refused = f"\n{problem}"
        if time.monotonic() >= deadline:
            raise Waiting(
                f"{what} still needs an approval of its present content by somebody other than its author "
                "and whoever pushed to it; their second accounts do not count. "
                f"Run this again afterwards.{refused}"
            )
        if not told:
            say(f"{what} needs somebody's approval; waiting")
            told = True
        time.sleep(10)


def finish(number, say=lambda text: None, timeout=1500, guard=None):
    """Merge a checked pull request once somebody else approved it; then this checkout follows.

    `guard`: a context manager for what has to happen right before the merge. It is entered after the approval, so that
    nothing is held while this waits for a person.
    """
    api = gitea()

    def call(method, path, body=None):
        return api.call(method, f"/repos/{BLUEPRINT}{path}", body)

    def merge_head(head):
        body = {"Do": "merge", "head_commit_id": head, "delete_branch_after_merge": True}
        call("POST", f"/pulls/{number}/merge", body)

    def approved(then, timeout):
        merge_reviewed(
            partial(gitea_approved, call, number),
            then,
            r"approv|try again|head out of date|cannot lock ref",
            f"Pull request {number} in {BLUEPRINT}",
            say,
            timeout,
        )

    if guard:
        approved(lambda head: None, timeout)
        timeout = 60
    with guard() if guard else nullcontext():
        approved(merge_head, timeout)
        follow()


EVERYWHERE = ["0.0.0.0/0", "::/0"]


def netdisco_scope(networks, config):
    """`config` (NETDISCO_WITH_CONFIGURATION) with Netdisco allowed to contact only `networks`."""
    # Every action has a list of its own, and a device Netdisco knows is walked without being discovered again.
    actions = ("discover_only", "macsuck_only", "arpnip_only", "nbtstat_only")
    wanted = config | dict.fromkeys(actions, networks)
    # An empty list of the allowed means all to Netdisco: with no network left, everything is denied instead.
    if not networks:
        return wanted | {"devices_no": EVERYWHERE}
    return wanted | {key: [] for key in ("devices_no", "discover_no") if wanted.get(key) == EVERYWHERE}


def syslog_scope(networks):
    """Whom the syslog receiver takes for a switch (deploy/compose/syslog/syslog-ng.conf). It listens on IPv4."""
    # With no network left it is nobody: an empty filter would let everybody in.
    wanted = [f'netmask("{one}")' for one in networks if ":" not in one] or ['netmask("0.0.0.0/32")']
    wanted = " or ".join(wanted)
    if settings.get("SYSLOG_SWITCHES") == f"'{wanted}'":
        return
    if "syslog" in settings.get("COMPOSE_PROFILES").split(","):
        env = {"SYSLOG_SWITCHES": wanted}
        compose("up", "-d", "--wait", "--wait-timeout", "180", "syslog", env=env)
    # Last, so that a failed restart is tried again. The outer quotes make Compose take it literally.
    settings.set(SYSLOG_SWITCHES=f"'{wanted}'")


def polling_scope(networks):
    """Keep Netdisco's allowlist, and whom the syslog receiver listens to, in step with management networks, without changing
    SNMP credentials."""
    if not settings.path.exists():
        return
    _netdisco_follows(networks)
    syslog_scope(networks)


def _netdisco_follows(networks):
    raw = settings.get("NETDISCO_WITH_CONFIGURATION")
    if not raw:
        return
    config = json.loads(raw)
    wanted = netdisco_scope(networks, config)
    if changed := wanted != config:
        raw = json.dumps(wanted, separators=(",", ":"))
        settings.set(NETDISCO_WITH_CONFIGURATION=raw, NETDISCO_SCOPE_APPLIED="")
    # NETDISCO_SCOPE_APPLIED is written only after Netdisco restarted with it, so a failed restart is tried again.
    applied = sha256(raw.encode()).hexdigest()
    if "netdisco" in settings.get("COMPOSE_PROFILES").split(",") and (
        changed or settings.get("NETDISCO_SCOPE_APPLIED") != applied
    ):
        settings.set(NETDISCO_SCOPE_APPLIED="")
        compose("up", "-d", "--wait", "--wait-timeout", "180", "nd-backend")
        settings.set(NETDISCO_SCOPE_APPLIED=applied)


def scope_of(path):
    """The networks Netdisco may contact under the settings at `path`. Settings nobody can use allow none."""
    import yaml

    from netops_inventory.onboard import networks

    try:
        return [str(network) for network in networks(path)]
    except (TypeError, ValueError, yaml.YAMLError) as problem:
        polling_scope([])
        raise Stopped(
            f"Netdisco contacts nothing until inventory/onboarding.yml is corrected:\n{problem}"
        ) from None


def follow():
    """Bring this folder to what is merged in the platform's Gitea. Uncommitted edits stay, or stop it when they clash."""
    git("fetch", "-q", GITEA_REPO, "main")
    # A commit that brings nothing (a merge, a repeated check) is no reason to stay behind.
    if git("rev-list", "-n1", "FETCH_HEAD..HEAD") and git("diff", "--name-only", "FETCH_HEAD...HEAD"):
        raise Stopped(
            "This folder has commits the platform's Git does not have, so it cannot follow it. For a new version run "
            "sh setup.sh install. Settings are changed in network/settings (docs/settings.md), not here"
        )

    def names(*args):
        return set(filter(None, git(*args, "-z").split("\0")))

    before = git("rev-parse", "HEAD").strip()
    merged = names("diff", "--no-renames", "--name-only", before, "FETCH_HEAD")
    removed = names("diff", "--no-renames", "--name-only", "--diff-filter=D", before, "FETCH_HEAD")
    edited = names("diff", "--name-only", "HEAD") | names("ls-files", "--others", "--exclude-standard")
    git("reset", "-q", "--mixed", "FETCH_HEAD")
    # After publish() the published files already have the merged content. Everything else merged is still the old text.
    behind = (names("diff", "--name-only") & merged) | {
        name for name in removed if (ROOT / name).exists()
    }
    if clash := sorted(behind & edited):
        git("reset", "-q", "--mixed", before)
        raise Stopped(
            "Edited here and also changed in Gitea. Put your edit there as a pull request, or discard it with "
            "git checkout: " + ", ".join(clash)
        )
    for name in behind & removed:
        (ROOT / name).unlink()
    if changed := sorted(behind - removed):
        git("checkout", "-q", "--", *changed)
    scope = "inventory/onboarding.yml"
    if scope in merged:
        polling_scope([] if scope in removed else scope_of(ROOT / scope))
