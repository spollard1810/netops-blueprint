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
import time
from contextlib import nullcontext
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "state"
FOUNDATION = STATE / "foundation"
ADMIN = FOUNDATION / "admin"
LOG = STATE / "setup.log"
BLUEPRINT = "network/blueprint"
CHECK = "offline-acceptance / acceptance (pull_request)"


class Stopped(RuntimeError):
    """A problem the operator can act on; the text is shown as it is."""


def save(path, text, mode=0o600):
    """Write a private file in place: some are bind-mounted into containers and must keep their inode."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", newline="\n"
    ) as out:
        out.write(text)
    path.chmod(mode)


def stored(name):
    """A generated login kept in state/foundation/admin, or ""."""
    path = ADMIN / name
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def password(name):
    if not stored(name):
        save(ADMIN / name, secrets.token_urlsafe(28) + "\n")
    return stored(name)


def run(*command, data=None, source=None, output=None, env=None, check=True, timeout=1800):
    """Output of a command. A failure is logged and shown with its last lines; `data` and `env` never are.

    For binary data: `source` is an open file to read from, `output` a path to write to.
    """
    with open(output, "wb") if output else nullcontext(subprocess.PIPE) as out:
        done = subprocess.run(
            [str(part) for part in command],
            cwd=ROOT,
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


def reviewed(name):
    """One of the plan/apply scripts, for a first installation: applies exactly the plan it just made."""
    plan = script(name, "plan")
    for line in plan.splitlines():
        if line.lower().startswith("plan sha256: "):
            return plan + script(name, "apply", line.split(": ", 1)[1].strip())
    return plan


class Settings:
    """state/foundation/compose.env"""

    path = FOUNDATION / "compose.env"

    def get(self, key):
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1]
        return ""

    def set(self, **values):
        """True when something changed."""
        lines = self.path.read_text(encoding="utf-8").splitlines()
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
            save(self.path, "\n".join(lines) + "\n")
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
    def _as(token, *args, data=""):
        return inside("openbao", "bao", *args, env={"BAO_TOKEN": token}, data=data)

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
        """Create the store once. The first administrator token is replaced by the recovery key at once."""
        if not self.status().get("initialized"):
            if self.file.exists():
                raise Stopped(
                    "The data of the secrets store is gone. Restore it; do not start a new one."
                )
            made = json.loads(
                inside(
                    *("openbao", "bao", "operator", "init", "-recovery-shares=1"),
                    *("-recovery-threshold=1", "-format=json"),
                )
            )
            save(self.file, json.dumps({"keys": made["recovery_keys_b64"]}) + "\n")
            self.ready()
            self._as(made["root_token"], "token", "revoke", "-self")
        self.ready()

    def put(self, path, **fields):
        self.bao("kv", "put", "-mount=netops", path, "-", data=json.dumps(fields))

    def stored_at(self, path):
        """When the present value was stored (ISO time), or ""."""
        text = inside(
            *("openbao", "bao", "kv", "metadata", "get", "-mount=netops", "-format=json", path),
            env={"BAO_TOKEN": self.token()},
            check=False,
        )
        if not text.strip().startswith("{"):
            return ""
        data = json.loads(text)["data"]
        return data["versions"][str(data["current_version"])]["created_time"]

    def get(self, path):
        """The stored fields, or {}."""
        text = inside(
            *("openbao", "bao", "kv", "get", "-mount=netops", "-format=json", path),
            env={"BAO_TOKEN": self.token()},
            check=False,
        )
        return json.loads(text)["data"]["data"] if text.strip().startswith("{") else {}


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


def _who():
    """Gitea only sees the setup account; the person is whoever is signed in on this server."""
    return f"By {os.environ.get('SUDO_USER') or getpass.getuser()} on {os.uname().nodename}"


def publish(files, title, say=lambda text: None, timeout=1500):
    """Put settings files of this checkout into Git like any change: branch, pull request, checks, merge.

    `files`: {path: text}. False when Git already has exactly these.
    """
    api, repo = gitea(), f"/repos/{BLUEPRINT}"
    changes = []
    for path, text in sorted(files.items()):
        now = api.call("GET", f"{repo}/contents/{path}?ref=main", missing=True)
        content = base64.b64encode(text.encode()).decode()
        if now is None:
            changes.append({"operation": "create", "path": path, "content": content})
        elif base64.b64decode(now["content"]) != text.encode():
            changes.append({"operation": "update", "path": path, "content": content, "sha": now["sha"]})
    if not changes:
        return False
    branch = "setup-" + secrets.token_hex(4)
    api.call(
        "POST",
        f"{repo}/contents",
        {"branch": "main", "new_branch": branch, "message": f"{title}\n\n{_who()}", "files": changes},
    )
    merge(branch, title, say, timeout)
    return True


def check_state(commit):
    """What the required check says about a commit: pending, success, failure, error."""
    found = gitea().call("GET", f"/repos/{BLUEPRINT}/commits/{commit}/status", missing=True) or {}
    return next((s["status"] for s in found.get("statuses") or [] if s["context"] == CHECK), "pending")


def merge(branch, title, say=lambda text: None, timeout=1500):
    """Pull request for a branch, its checks, merge; then this checkout follows."""
    api, repo = gitea(), f"/repos/{BLUEPRINT}"
    # A run that was interrupted left its pull request open.
    opened = api.call("GET", f"{repo}/pulls?state=open&limit=50") or []
    pull = next((p for p in opened if p["head"]["ref"] == branch), None) or api.call(
        "POST", f"{repo}/pulls", {"head": branch, "base": "main", "title": title}
    )
    say(f"Pull request {pull['number']} is open, waiting for its checks")
    deadline, state = time.monotonic() + timeout, "pending"
    while state == "pending":
        if time.monotonic() > deadline:
            raise Stopped(f"The checks of pull request {pull['number']} did not finish; see Gitea")
        time.sleep(5)
        state = check_state(pull["head"]["sha"])
    if state != "success":
        raise Stopped(
            f"The checks of pull request {pull['number']} failed; open it in Gitea to see why"
        )
    deadline, told = time.monotonic() + timeout, False
    while True:
        try:
            api.call(
                "POST",
                f"{repo}/pulls/{pull['number']}/merge",
                {"Do": "merge", "delete_branch_after_merge": True},
            )
            break
        except Stopped as problem:
            if "approval" not in str(problem).lower():
                raise
            # gitops/gitea/branches.yml `required_approvals`: somebody else has to look at it first.
            if time.monotonic() > deadline:
                raise Stopped(
                    f"Pull request {pull['number']} still needs an approval in Gitea. Run this again afterwards."
                ) from None
            if not told:
                say(f"Pull request {pull['number']} needs somebody's approval in Gitea; waiting")
                told = True
            time.sleep(10)
    follow()


def follow():
    """Bring this folder to what is merged in the platform's Gitea. Uncommitted edits stay, or stop it when they clash."""
    git("fetch", "-q", GITEA_REPO, "main")
    if git("rev-list", "-n1", "FETCH_HEAD..HEAD"):
        raise Stopped(
            "This folder has commits the platform's Git does not have, so it cannot follow it. Bring them there first: "
            "sh setup.sh install"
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
