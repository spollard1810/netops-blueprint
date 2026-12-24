"""The platform's own services as seen from the host: Compose, OpenBao, Gitea, NetBox and Semaphore.

Everything goes to 127.0.0.1 or through `docker compose exec`, with the logins install.py keeps in
state/foundation/admin (readable by the installing user only).
"""

import base64
import json
import os
import re
import secrets
import subprocess
import time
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


def run(*command, data=None, env=None, check=True, timeout=1800):
    """Output of a command. A failure is logged and shown with its last lines; `data` and `env` never are."""
    done = subprocess.run(
        [str(part) for part in command],
        cwd=ROOT,
        input=data,
        text=True,
        capture_output=True,
        env={**os.environ, **(env or {})},
        timeout=timeout,
    )
    if check and done.returncode:
        text = (done.stdout + done.stderr).strip()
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
    """OpenBao with the first administrator token, which exists until the unlock keys are handed over."""

    file = ADMIN / "openbao-init.json"

    def administrator(self):
        return bool(os.environ.get("BAO_TOKEN")) or self.file.is_file()

    def token(self):
        if token := os.environ.get("BAO_TOKEN"):
            return token
        if not self.file.is_file():
            raise Stopped(
                "Sign in as OpenBao administrator first: sh setup.sh onboard asks for it at the start"
            )
        return json.loads(self.file.read_text())["root_token"]

    def add_administrator(self, name, secret):
        """An account that may do everything, tried before anything relies on it."""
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
        """A one-hour token, or Stopped."""
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise Stopped("not a user name")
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

    def bao(self, *args, data=None):
        return inside("openbao", "bao", *args, env={"BAO_TOKEN": self.token()}, data=data or "")

    def initialize(self):
        """Create the store once and open it. Keys go to a private file until the onboarding hands them over."""
        status = self.status()
        if not status.get("initialized"):
            answer = inside(
                *("openbao", "bao", "operator", "init", "-key-shares=5", "-key-threshold=3"),
                "-format=json",
            )
            save(self.file, answer)
            status = self.status()
        if status.get("sealed"):
            if not self.file.is_file():
                raise Stopped(
                    "The secrets store is locked, as after every restart. "
                    "Unlock it with 3 of the 5 keys: sh automation/openbao.sh unseal"
                )
            keys = json.loads(self.file.read_text())["unseal_keys_b64"]
            for key in keys[: status["t"]]:
                inside("openbao", "bao", "operator", "unseal", key)

    def put(self, path, **fields):
        self.bao("kv", "put", "-mount=netops", path, "-", data=json.dumps(fields))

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

    def set_login(self, project, git_password, secret_id):
        """The two values OpenTofu leaves to a person: the Git login and the project's OpenBao login."""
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
        lines = [row["output"] for row in self.http.call("GET", f"{base}/tasks/{task}/output") or []]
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
        {"branch": "main", "new_branch": branch, "message": title, "files": changes},
    )
    merge(branch, title, say, timeout)
    return True


def merge(branch, title, say=lambda text: None, timeout=1500):
    """Pull request for a branch, its checks, merge; then this checkout follows."""
    api, repo = gitea(), f"/repos/{BLUEPRINT}"
    pull = api.call("POST", f"{repo}/pulls", {"head": branch, "base": "main", "title": title})
    say(f"Pull request {pull['number']} opened, waiting for its checks")
    deadline, state = time.monotonic() + timeout, "pending"
    while state == "pending":
        if time.monotonic() > deadline:
            raise Stopped(f"The checks of pull request {pull['number']} did not finish; see Gitea")
        time.sleep(5)
        found = api.call("GET", f"{repo}/commits/{pull['head']['sha']}/status")["statuses"] or []
        state = next((s["status"] for s in found if s["context"] == CHECK), "pending")
    if state != "success":
        raise Stopped(
            f"The checks of pull request {pull['number']} failed; open it in Gitea to see why"
        )
    api.call(
        "POST",
        f"{repo}/pulls/{pull['number']}/merge",
        {"Do": "merge", "delete_branch_after_merge": True},
    )
    follow()


def follow():
    """Move this checkout to Gitea's main; its files already have that content."""
    git("fetch", "-q", GITEA_REPO, "main")
    git("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")
    git("reset", "-q", "--mixed", "FETCH_HEAD")
