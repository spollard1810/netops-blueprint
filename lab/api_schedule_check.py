"""An API integration on a schedule: two runs, a refused login, the hold and the way back, in a real Semaphore with the
login in a real OpenBao. Nobody starts a run by hand.

    docker build -t netops-lab-runner -f deploy/runner/Dockerfile .
    .venv/bin/python -m lab.api_schedule_check netops-lab-runner       about six minutes

On a lab host with Docker. Playbooks, code and schedule are this checkout's; the integration and its source are made up. Server
and runner are one container here, two in an installation. Semaphore answers on 127.0.0.1 only, and nothing is left behind.
"""

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from base64 import b64encode
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from shutil import copytree, ignore_patterns

import requests
import yaml

from lab.https import server
from netops import api_job
from tests.test_api_job import DEFINITION, LOGIN, PROFILE

ROOT = Path(__file__).resolve().parents[1]
NAME = "lab_inventory"
JOB = f"api_{NAME}"
FILES = "/var/lib/semaphore/netops-api"
SEMAPHORE = f"netops-lab-schedule-{os.getpid()}"
BAO = f"{SEMAPHORE}-bao"


def docker(*argv, check=True, **more):
    done = subprocess.run(["docker", *argv], capture_output=True, text=True, **more)
    if check and done.returncode:
        raise SystemExit(f"docker {argv[0]}: {done.stderr.strip()}")
    return done.stdout.strip()


def inside(*argv, **more):
    return docker("exec", SEMAPHORE, *argv, **more)


def until(what, test, limit=180):
    deadline = time.monotonic() + limit
    while not (result := test()):
        if time.monotonic() > deadline:
            raise SystemExit(f"FAIL {what}: not within {limit} seconds")
        time.sleep(1)
    return result


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def source():
    """The made-up API, beside Semaphore: two switches for the right login, 401 for everybody while /tmp/refuse is there."""
    login = f"Bearer {Path('/lab/api-token').read_text()}"
    rows = [
        {"id": n, "Caption": f"switch-{n}", "ObservedAt": f"2026-01-02T03:04:0{n}Z"} for n in (1, 2)
    ]

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            good = self.headers["Authorization"] == login and not Path("/tmp/refuse").exists()
            status, answer = (200, {"data": {"devices": rows}}) if good else (401, {})
            with open("/tmp/requests", "a") as log:
                log.write(f"{self.path} {status}\n")
            body = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with server(Api, port=8443) as (_, certificate):
        Path("/tmp/source.pem").write_bytes(Path(certificate).read_bytes())
        time.sleep(3600)


def enroll(checkout):
    """The integration as a reviewed release would bring it (docs/connectors.md, Publish the job)."""
    definition, profile = DEFINITION | {"id": NAME}, PROFILE | {"url": "https://127.0.0.1:8443"}
    (checkout / "inventory/integrations").mkdir(exist_ok=True)
    (checkout / f"inventory/integrations/{NAME}.json").write_text(json.dumps(definition))
    (checkout / "automation/api-profiles.json").write_text(json.dumps({profile["id"]: profile}))
    job = {
        "access": "read",
        "approval": "reviewed-policy-file",
        "api_profile": profile["id"],
        "survey": [],
        "playbook": api_job.PLAYBOOK,
        "definition_sha256": api_job.digest(definition),
        "profile_sha256": api_job.digest(profile),
    }
    for path, section, entries in (
        ("catalog.yml", "jobs", {JOB: job}),
        ("secrets.yml", "paths", {LOGIN: {"NETOPS_API_TOKEN": "token"}}),
        ("secrets.yml", "jobs", {JOB: [LOGIN]}),
    ):
        file = checkout / "automation" / path
        document = yaml.safe_load(file.read_text(encoding="utf-8"))
        document[section] |= entries
        file.write_text(yaml.safe_dump(document), encoding="utf-8")


def openbao(folder):
    """OpenBao with this one login. Returns what the job needs to read it."""
    image = re.search(
        r"image: (\S+@sha256:\w+)", (ROOT / "deploy/compose/services/openbao.yaml").read_text()
    )[1]
    root = secrets.token_hex(16)
    options = ("server", "-dev", "-dev-tls", "-dev-tls-cert-dir=/tmp", "-dev-no-store-token")
    # Semaphore joins this container's network, so everything below is 127.0.0.1 to a job.
    docker(
        *("run", "-d", "--name", BAO, "--memory", "256m", "--publish", "127.0.0.1::3000"),
        *("-e", "BAO_DEV_ROOT_TOKEN_ID", "--entrypoint", "bao", image, *options),
        env=os.environ | {"BAO_DEV_ROOT_TOKEN_ID": root},
    )
    client = {
        "BAO_ADDR": "https://127.0.0.1:8200",
        "BAO_CACERT": "/tmp/vault-ca.pem",
        "BAO_TOKEN": root,
    }

    def bao(*argv, check=True, **more):
        names = [part for name in client for part in ("-e", name)]
        stdin = ("-i",) if more else ()
        return docker(
            "exec", *stdin, *names, BAO, "bao", *argv, check=check, env=os.environ | client, **more
        )

    until("OpenBao", lambda: bao("status", check=False))
    token = secrets.token_hex(16)
    (folder / "api-token").write_text(token)
    (folder / "bao.pem").write_text(docker("exec", BAO, "cat", client["BAO_CACERT"]))
    bao("secrets", "enable", "-path=netops", "-version=2", "kv")
    bao("auth", "enable", "approle")
    rule = f'path "netops/data/{LOGIN}" {{ capabilities = ["read"] }}\n'
    bao("policy", "write", "auto", "-", input=rule)
    bao("write", "auth/approle/role/auto", "token_policies=auto", "token_ttl=5m")
    bao("kv", "put", "-mount=netops", LOGIN, f"token={token}")
    return {
        "BAO_ADDR": client["BAO_ADDR"],
        "BAO_CACERT": "/lab/bao.pem",
        "BAO_ROLE_ID": bao("read", "-field=role_id", "auth/approle/role/auto/role-id"),
        "REQUESTS_CA_BUNDLE": "/tmp/source.pem",
    }, bao("write", "-f", "-field=secret_id", "auth/approle/role/auto/secret-id")


def semaphore(folder, image):
    """Semaphore with the made-up source beside it. Returns call(method, path, body)."""
    password = secrets.token_hex(16)
    keys = ("cookie_hash", "cookie_encryption", "access_key_encryption")
    config = {key: b64encode(secrets.token_bytes(32)).decode() for key in keys}
    config |= {
        "dialect": "sqlite",
        "sqlite": {"host": "/var/lib/semaphore/lab.sqlite"},
        "port": ":3000",
    }
    config |= {"tmp_path": "/tmp/semaphore", "forwarded_env_vars": ["ANSIBLE_COLLECTIONS_PATH", "HOME"]}
    (folder / "config.json").write_text(json.dumps(config))
    account = "--admin --login lab --name lab --email lab@example.org --config /lab/config.json"
    start = (
        f'semaphore user add {account} --password "$PASSWORD" && unset PASSWORD && '
        "{ PYTHONPATH=/lab/checkout python -m lab.api_schedule_check source & } && "
        "exec semaphore server --config /lab/config.json"
    )
    docker(
        *("run", "-d", "--name", SEMAPHORE, "--network", f"container:{BAO}", "--memory", "1g"),
        *("-v", f"{folder}:/lab:ro", "--tmpfs", "/var/lib/semaphore:uid=1001,mode=0700"),
        *("--tmpfs", "/tmp:mode=1777", "-e", "HOME=/tmp", "-e", "PASSWORD"),
        *("--workdir", "/tmp", "--entrypoint", "sh", image, "-c", start),
        env=os.environ | {"PASSWORD": password},
    )
    http = requests.Session()
    base = f"http://{docker('port', BAO, '3000').splitlines()[0]}/api"

    def call(method, path, body=None):
        answer = http.request(method, base + path, json=body, timeout=30)
        answer.raise_for_status()
        return answer.json() if answer.content else None

    def signed_in():
        try:
            call("POST", "/auth/login", {"auth": "lab", "password": password})
        except requests.RequestException:
            return False
        return inside("ls", "/tmp/source.pem", check=False)

    until("Semaphore and the made-up source", signed_in)
    return call


def enable(call, environment, secret):
    """The job and its schedule, as gitops/semaphore/main.tf makes them. Returns the path of the project."""
    project = call("POST", "/projects", {"name": "NetOps automatic", "max_parallel_tasks": 1})["id"]
    base = f"/project/{project}"

    def add(kind, name, **fields):
        body = {"project_id": project, "name": name} | fields
        return call("POST", f"{base}/{kind}", body)["id"]

    none = add("keys", "no login", type="none")
    template = add(
        "templates",
        JOB,
        app="ansible",
        playbook="automation/job.yml",
        arguments=json.dumps(["--extra-vars", json.dumps({"operation": JOB})]),
        repository_id=add(
            "repositories", "blueprint", git_url="/lab/checkout", git_branch="", ssh_key_id=none
        ),
        inventory_id=add(
            *("inventory", "localhost"),
            type="static",
            inventory="localhost ansible_connection=local",
            ssh_key_id=none,
        ),
        environment_id=add(
            *("environment", "openbao"),
            json="{}",
            env=json.dumps(environment),
            secrets=[{"name": "BAO_SECRET_ID", "secret": secret, "type": "env", "operation": "create"}],
        ),
    )
    add("schedules", JOB, template_id=template, cron_format="* * * * *", active=True)
    return base


def check(call, base):
    def runs(after=0):
        rows = [row for row in call("GET", f"{base}/tasks") if row["id"] > after]
        ended = [row for row in rows if row["status"] in ("success", "error", "stopped")]
        return sorted(ended, key=lambda row: row["id"])

    def asked():
        return inside("cat", "/tmp/requests").splitlines()

    def snapshot():
        return inside("sha256sum", f"{FILES}/{NAME}.json")

    good, bad = "/devices 200", "/devices 401"
    first = until("two runs", lambda: (ended := runs())[1:] and ended)
    expect("two runs by the schedule succeed", [row["status"] for row in first], ["success"] * 2)
    expect("each asked the source once", asked(), [good] * 2)
    before = snapshot()

    inside("touch", "/tmp/refuse")
    refused = until("the next run", lambda: runs(first[-1]["id"]))[0]
    expect("a refused login fails the run", refused["status"], "error")
    expect("it is not sent a second time", asked()[2:], [bad])
    expect("the last good snapshot stays", snapshot(), before)

    inside("rm", "/tmp/refuse")
    held = until("the run after it", lambda: runs(refused["id"]))[0]
    expect("the next run is refused, although the login works again", held["status"], "error")
    expect("it asked the source nothing", asked()[3:], [])

    said = "\n".join(row["output"] for row in call("GET", f"{base}/tasks/{refused['id']}/output"))
    transaction = re.search(r"transaction ([0-9a-f-]{36})", said)[1]

    def runtime(*argv):
        return inside("python", "-m", "netops.api_runtime", *argv, "--directory", FILES)

    began = json.loads(runtime("trace", transaction).splitlines()[0])
    expect("its trace names the run", (began["task"], began.get("by")), (refused["id"], None))
    runtime("resume", PROFILE["id"], "--transaction", transaction, "--by", "lab")
    ended = json.loads(runtime("trace", transaction).splitlines()[-1])
    expect("and who released it", (ended["code"], ended["by"]), ("hold_resumed", "lab"))
    again = until("a run after the release", lambda: runs(held["id"]))[0]
    expect("after the release it reads again", (again["status"], asked()[3:]), ("success", [good]))
    started = {(row.get("user_id"), bool(row.get("schedule_id"))) for row in runs()}
    expect("nobody started any of these runs", started, {(None, True)})


def main(image):
    with tempfile.TemporaryDirectory(prefix="netops-lab-") as temp:
        folder = Path(temp)
        try:
            left_out = ignore_patterns(".git", ".venv", ".cache", "state", "__pycache__")
            copytree(ROOT, folder / "checkout", ignore=left_out)
            enroll(folder / "checkout")
            environment, secret = openbao(folder)
            folder.chmod(0o755)  # random logins of these two containers only
            call = semaphore(folder, image)
            check(call, enable(call, environment, secret))
        finally:
            docker("rm", "--force", "--volumes", SEMAPHORE, BAO, check=False)
    print("SCHEDULE PASSED")


if __name__ == "__main__":
    source() if sys.argv[1:] == ["source"] else main(*sys.argv[1:] or ["netops/runner:dev"])
