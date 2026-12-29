"""Release gate for P0 6-9, 16 and 17: the real API job on short-lived OpenBao credentials, in an empty lab/vm.sh guest.

    .venv/bin/python -m lab.release_credentials

The pinned OpenBao image runs with the shipped configuration on an internal Docker network. An AppRole login issues each
credential. A loopback HTTPS source accepts a request only if OpenBao itself accepts its bearer token for the source's
path, so scope, expiry and revocation are OpenBao's decisions. `python -m netops.api_job` runs from a private checkout
with one synthetic enrollment; alerts go to a loopback HTTPS sink of the profile's owner. All data is synthetic, and no
real provider, owner or installation is contacted or signed off.
"""

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

from lab import https
from lab.feedback.lease_check import COMPOSE, SANDBOX, _docker, _need
from lab.recovery_check import _empty_guest
from lab.release_evidence import publish
from netops import api_job

ROOT = Path(__file__).resolve().parents[1]
TTL = 8  # seconds: every source lease, not renewable past it
PAGES = 3
MOUNT = "lab-source"
SCOPE = f"{MOUNT}/data/inventory"  # reading it is what the source accepts a token for
OUTSIDE = f"{MOUNT}/data/other"
ROLE, FOREIGN = "lab-source", "lab-other"
PROFILE, INTEGRATION, INDEPENDENT = "inventory_read", "inventory", "public_inventory"
LOOKUP = 'path "auth/token/lookup-self" { capabilities = ["read"] }\n'


def _http(method, url, **kwargs):
    """One request that no proxy, netrc or CA setting of this host can steer."""
    with requests.Session() as session:
        session.trust_env = False
        return session.request(method, url, allow_redirects=False, **kwargs)


def _until(condition, seconds, what):
    deadline = time.monotonic() + seconds
    while not condition():
        _need(time.monotonic() < deadline, what)
        time.sleep(0.1)


class Store:
    """The disposable OpenBao server, over its HTTP API."""

    def __init__(self, name):
        self.name = name
        self.url = ""
        self.operator = ""
        self.secrets = []  # every credential made here; none may show up on any surface read at the end
        self.errors = []  # what OpenBao said when it refused

    def locate(self):
        address = _docker(
            "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", self.name
        ).stdout.strip()
        _need(address, "OpenBao has no address on its network")
        self.url = f"http://{address}:8200"

    def call(self, method, path, token="", body=None, timeout=5):
        """(status, answer)."""
        headers = {"X-Vault-Token": token} if token else {}
        response = _http(method, f"{self.url}/v1/{path}", headers=headers, json=body, timeout=timeout)
        if not response.ok:
            self.errors.append(response.text)
            return response.status_code, None
        return response.status_code, response.json() if response.content else None

    def ok(self, method, path, **kwargs):
        status, answer = self.call(method, path, **kwargs)
        _need(status in (200, 204), f"OpenBao {method} {path} answered {status}")
        return answer

    def wait(self, query=""):
        """Without a query only an unsealed, active server answers 200."""

        def healthy():
            try:
                return _http("GET", f"{self.url}/v1/sys/health{query}", timeout=2).status_code == 200
            except requests.RequestException:
                return False

        _until(healthy, 30, "OpenBao did not answer")

    def setup(self, dataset):
        """A new store with one source scope, two AppRoles and an operator; the root token ends here."""
        self.wait("?uninitcode=200&sealedcode=200&standbyok=true")
        shares = {"recovery_shares": 1, "recovery_threshold": 1}
        made = self.ok("PUT", "sys/init", body=shares, timeout=30)
        root = made["root_token"]
        self.secrets += [root, *made["recovery_keys"], *made["recovery_keys_base64"]]
        self.wait()
        self.ok("POST", "sys/auth/approle", token=root, body={"type": "approle"})
        mount = {"type": "kv", "options": {"version": "2"}}
        self.ok("POST", f"sys/mounts/{MOUNT}", token=root, body=mount)
        value = {"data": {"dataset": dataset}}
        # A new KV v2 mount may refuse writes for a moment while it prepares its storage.
        _until(
            lambda: self.call("POST", SCOPE, token=root, body=value)[0] == 200,
            10,
            "the source scope could not be written",
        )
        self.ok("POST", OUTSIDE, token=root, body=value)
        policies = {
            ROLE: f'path "{SCOPE}" {{ capabilities = ["read"] }}\n{LOOKUP}',
            FOREIGN: f'path "{OUTSIDE}" {{ capabilities = ["read"] }}\n{LOOKUP}',
            "lab-operator": 'path "auth/token/revoke-accessor" { capabilities = ["update"] }\n',
        }
        for role in (ROLE, FOREIGN):
            base = f"auth/approle/role/{role}"
            policies["lab-operator"] += (
                f'path "{base}/role-id" {{ capabilities = ["read"] }}\n'
                f'path "{base}/secret-id" {{ capabilities = ["update"] }}\n'
            )
        for name, policy in policies.items():
            self.ok("PUT", f"sys/policies/acl/{name}", token=root, body={"policy": policy})
        for role in (ROLE, FOREIGN):
            settings = {
                "token_policies": [role],
                "token_no_default_policy": True,
                "token_ttl": f"{TTL}s",
                "token_max_ttl": f"{TTL}s",
                "secret_id_ttl": "60s",
                "secret_id_num_uses": 1,
            }
            self.ok("POST", f"auth/approle/role/{role}", token=root, body=settings)
        operator = {"policies": ["lab-operator"], "no_default_policy": True, "ttl": "10m"}
        self.operator = self.ok("POST", "auth/token/create-orphan", token=root, body=operator)["auth"][
            "client_token"
        ]
        self.secrets.append(self.operator)
        self.ok("POST", "auth/token/revoke-self", token=root)
        _need(self.call("GET", SCOPE, token=root)[0] == 403, "the root token still works")

    def login(self, role=ROLE):
        """A fresh AppRole login with a new single-use secret ID."""
        base = f"auth/approle/role/{role}"
        role_id = self.ok("GET", f"{base}/role-id", token=self.operator)["data"]["role_id"]
        issued = self.ok("POST", f"{base}/secret-id", token=self.operator)["data"]
        self.secrets += [role_id, issued["secret_id"]]
        body = {"role_id": role_id, "secret_id": issued["secret_id"]}
        auth = self.ok("POST", "auth/approle/login", body=body)["auth"]
        self.secrets.append(auth["client_token"])
        _need(
            auth["lease_duration"] == TTL and auth["token_policies"] == [role],
            "the lease is not short or not scoped to its role",
        )
        return auth

    def revoke(self, auth):
        body = {"accessor": auth["accessor"]}
        self.ok("POST", "auth/token/revoke-accessor", token=self.operator, body=body)


class Source:
    """The simulated provider: it keeps no key of its own and asks OpenBao about every bearer token."""

    def __init__(self, store):
        self.store = store
        self.canary = f"synthetic-payload-{secrets.token_hex(16)}"
        self.seen = []  # (page, status) of every request for the protected collection
        self.after = {}  # page -> one action on its accepted request, before the answer
        self.denied_at = 0.0
        self.expiry_wait = 0.0

    def authorize(self, header):
        scheme, _, token = header.partition(" ")
        if scheme != "Bearer" or not token:
            return 401
        try:
            status = self.store.call("GET", "auth/token/lookup-self", token=token, timeout=2)[0]
            if status != 200:
                return 401 if status == 403 else 503
            status = self.store.call("GET", SCOPE, token=token, timeout=2)[0]
        except requests.RequestException:
            return 503
        return status if status in (200, 403) else 503

    def until_refused(self, header):
        """Hold an accepted page until OpenBao refuses its token; the lease runs on OpenBao's own clock."""
        started = time.monotonic()
        while self.authorize(header) == 200 and time.monotonic() - started < TTL + 5:
            time.sleep(0.1)
        self.expiry_wait = time.monotonic() - started

    def take(self):
        seen, self.seen = self.seen, []
        return seen

    def row(self, number, echo):
        # The unselected field echoes the credential back, as a careless provider would.
        return {
            "id": number,
            "Caption": f"lab-switch-{number}",
            "ObservedAt": f"2026-01-02T03:04:{number:02d}Z",
            "Debug": {"authorization": echo, "marker": self.canary},
        }

    def handler(self):
        source = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parts = urlsplit(self.path)
                if parts.path == "/public/devices":
                    rows = [source.row(number, "") for number in (1, 2)]
                    return self.answer(200, {"data": {"devices": rows}})
                if parts.path != "/devices":
                    return self.answer(404, {})
                page = int(parse_qs(parts.query).get("page", ["1"])[0])
                header = self.headers.get("Authorization", "")
                status = source.authorize(header)
                source.seen.append((page, status))
                if status != 200:
                    source.denied_at = time.monotonic()
                    body = {"error": "refused", "echo": header, "marker": source.canary}
                    return self.answer(status, body, {"X-Echo": header})
                if action := source.after.pop(page, None):
                    action(header)
                more = {"Link": f'</devices?page={page + 1}>; rel="next"'} if page < PAGES else {}
                self.answer(200, {"data": {"devices": [source.row(page, header)]}}, more)

            def answer(self, status, document, headers=()):
                body = json.dumps(document).encode()
                self.send_response(status)
                for name, value in dict(headers).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-API-Version", "2.0")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        return Handler


def _sink(received):
    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            received.append((self.path, f"{self.headers}{body}", time.monotonic()))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    return Sink


def _definition(integration, profile, path, pagination):
    return {
        "format": 1,
        "id": integration,
        "version": "1.0.0",
        "profile": profile,
        "operation": {
            "method": "GET",
            "path": path,
            "status": "200",
            "media": "application/json",
            "api_version": "2.0",
            "records": "data.devices",
            "fields": [
                {"path": "id", "type": "integer", "required": True},
                {"path": "Caption", "type": "string", "required": True},
                {"path": "ObservedAt", "type": "string", "required": True},
            ],
        },
        "overrides": {},
        "identity": "id",
        "mappings": [
            {"source": "Caption", "destination": "device.name", "transforms": []},
            {"source": "ObservedAt", "destination": "observation.timestamp", "transforms": []},
        ],
        "request": {
            "query": {},
            "headers": {},
            "timeout": 20,  # longer than a lease: the source holds one page until it has expired
            "rate": 20,
            "pagination": pagination,
        },
    }


class Checkout:
    """A private copy of what a run reads, its persistent output folder and everything its processes said."""

    def __init__(self, temp, url, environment):
        self.root = temp / "checkout"
        self.state = temp / "state/netops-api"
        self.archive = temp / "archive"
        self.archive.mkdir(mode=0o700)
        self.environment = environment
        self.history = []
        definitions = (
            _definition(INTEGRATION, PROFILE, "/devices", {"mode": "link", "max_pages": PAGES}),
            _definition(
                INDEPENDENT, "public_read", "/public/devices", {"mode": "none", "max_pages": 1}
            ),
        )
        profiles, jobs, grants = {}, {}, {}
        for definition, auth, owner in zip(
            definitions, ("bearer", "none"), ("network", "facilities"), strict=True
        ):
            profile, operation = definition["profile"], f"api_{definition['id']}"
            profiles[profile] = {
                "id": profile,
                "path": definition["operation"]["path"],
                "api_version": definition["operation"]["api_version"],
                "url": url,
                "auth": auth,
                "owner": owner,
                "timeout": 20,
                "rate": 20,
                "max_pages": definition["request"]["pagination"]["max_pages"],
                "query": {},
                "headers": {},
            }
            jobs[operation] = {
                "access": "read",
                "approval": "reviewed-policy-file",
                "api_profile": profile,
                "survey": [],
                "playbook": api_job.PLAYBOOK,
                "definition_sha256": api_job.digest(definition),
                "profile_sha256": api_job.digest(profiles[profile]),
            }
            grants[operation] = [f"api-{profile.replace('_', '-')}/read"] if auth != "none" else []
            self._write(api_job.DEFINITIONS / f"{definition['id']}.json", definition)
        self._write(Path("automation/api-profiles.json"), profiles)
        self._write(api_job.CATALOG, {"jobs": jobs})  # JSON is YAML
        self._write(api_job.SECRETS, {"jobs": grants})
        (self.root / "examples").mkdir()
        shutil.copyfile(
            ROOT / "examples/canonical.schema.json", self.root / "examples/canonical.schema.json"
        )
        self.owner = profiles[PROFILE]["owner"]
        self.enrolled = self.settings()

    def _write(self, relative, document):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")

    def settings(self):
        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def _python(self, *args, token=""):
        done = subprocess.run(
            [sys.executable, "-m", *args],
            cwd=self.root,
            env=self.environment | {"NETOPS_API_TOKEN": token},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.history.append(done.stdout + done.stderr)
        return done

    def output(self, integration=INTEGRATION):
        return self.state / f"{integration}.json"

    def traces(self):
        return set(self.state.glob("traces/*.jsonl"))

    def job(self, integration=INTEGRATION, token=""):
        """(succeeded, transaction IDs of the traces this run began)."""
        before = self.traces()
        output = self.output(integration)
        done = self._python("netops.api_job", integration, "--output", str(output), token=token)
        began = [path.stem for path in self.traces() - before]
        if done.returncode == 0:
            shutil.copyfile(output, self.archive / f"{len(self.history)}.json")
        return done.returncode == 0, began

    def runtime(self, *args):
        done = self._python("netops.api_runtime", *args, "--directory", str(self.state))
        _need(done.returncode == 0, f"api_runtime {args[0]} failed")
        return done.stdout

    def events(self, transaction):
        text = (self.state / f"traces/{transaction}.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]


def _records(path):
    return len(json.loads(path.read_text(encoding="utf-8")))


def _probe(url, bundle, token):
    """The source's answer to one direct request with this token."""
    return _http(
        "GET",
        f"{url}/devices",
        headers={"Authorization": f"Bearer {token}"},
        verify=bundle,
        timeout=10,
    ).status_code


def _complete(checkout, source, token):
    succeeded, began = checkout.job(token=token)
    _need(succeeded and len(began) == 1, "a run with a valid credential did not finish")
    _need(source.take() == [(page, 200) for page in range(1, PAGES + 1)], "not every page was read")
    _need(_records(checkout.output()) == PAGES, "the snapshot is not the complete collection")


def _denied(checkout, source, notices, token):
    """A run that loses its credential after page 1: (transaction, seconds from refusal to the owner's alert)."""
    before, alerts = checkout.output().read_bytes(), len(notices)
    succeeded, began = checkout.job(token=token)
    _need(not succeeded and len(began) == 1, "a run that lost its credential succeeded")
    transaction = began[0]
    _need(source.take() == [(1, 200), (2, 401)], "requests did not stop at the first refusal")
    _need(checkout.output().read_bytes() == before, "a partial collection replaced the snapshot")
    _need(len(notices) == alerts + 1, "the owner was not alerted exactly once")
    path, notice, received = notices[-1]
    _need(path == f"/owners/{checkout.owner}", "the alert did not reach the profile's owner")
    _need(PROFILE in notice and transaction in notice, "the alert names no profile or transaction")
    _need("Stage: collection." in notice, "the alert does not name the stage that was refused")
    _need(
        any(
            event.get("status") == 401
            and event.get("code") in ("auth_denied", "credential_expired")
            and event.get("outcome") in ("failed", "rejected")
            for event in checkout.events(transaction)
        ),
        "the trace does not show the refusal",
    )
    return transaction, received - source.denied_at


def _held_until_resumed(checkout, source, store, notices, transaction):
    """Even a fresh credential sends nothing until someone resumes the profile; then the run completes."""
    before, alerts = checkout.output().read_bytes(), len(notices)
    succeeded, _ = checkout.job(token=store.login()["client_token"])
    _need(not succeeded and source.take() == [], "a suspended profile sent a request")
    _need(checkout.output().read_bytes() == before, "a suspended profile changed its snapshot")
    _need(len(notices) == alerts, "a held run alerted again")
    checkout.runtime("resume", PROFILE, "--transaction", transaction, "--by", "lab")
    _complete(checkout, source, store.login()["client_token"])


def _qualify(store, source, checkout, notices, url, bundle):
    # 7: a short-lived credential for one scope, obtained at execution.
    first = store.login()
    token = first["client_token"]
    _need(store.call("GET", OUTSIDE, token=token)[0] == 403, "the source token reads outside its scope")
    other = store.login(FOREIGN)["client_token"]
    _need(_probe(url, bundle, other) == 403, "the source took a token of another scope")
    source.take()
    _complete(checkout, source, token)
    print(f"observed: profile {PROFILE}, {TTL}s lease for one scope, {PAGES}/{PAGES} pages")

    # 6: the provider retires the credential and issues another; nothing enrolled changes.
    store.revoke(first)
    token = store.login()["client_token"]
    _need(
        (_probe(url, bundle, first["client_token"]), _probe(url, bundle, token)) == (401, 200),
        "the old credential still works or the new one does not",
    )
    source.take()
    _complete(checkout, source, token)
    _need(checkout.settings() == checkout.enrolled, "rotation changed the enrolled settings")
    print("observed: rotated; the old credential refused, the next run succeeded unchanged")

    # 8: the lease ends between page 1 and page 2.
    token = store.login()["client_token"]
    source.after[1] = source.until_refused
    expired, expired_alert = _denied(checkout, source, notices, token)
    _held_until_resumed(checkout, source, store, notices, expired)
    print("observed: expired after page 1; incomplete, suspended, owner alerted, resumed by CLI")

    # 9: revocation between page 1 and page 2.
    auth = store.login()
    source.after[1] = lambda _: store.revoke(auth)
    revoked, revoked_alert = _denied(checkout, source, notices, auth["client_token"])
    _need(revoked in checkout.runtime("trace", revoked), "the central trace search found nothing")
    _held_until_resumed(checkout, source, store, notices, revoked)
    print("observed: revoked after page 1; no further call until the deliberate CLI resume")

    # 16: the credential provider stops.
    held = store.login()["client_token"]
    before, alerts = checkout.output().read_bytes(), len(notices)
    _docker("stop", store.name)
    try:
        store.login()
    except requests.RequestException:
        pass
    else:
        raise SystemExit("FAILED: a login succeeded during the outage")
    succeeded, _ = checkout.job()
    _need(not succeeded and source.take() == [], "a run without a credential sent a request")
    succeeded, _ = checkout.job(token=held)
    _need(not succeeded and source.take() == [(1, 503)], "the source did not fail closed")
    _need(checkout.output().read_bytes() == before, "the outage changed the snapshot")
    _need(len(notices) == alerts, "an outage was reported as revoked access")
    succeeded, _ = checkout.job(INDEPENDENT)
    independent = _records(checkout.output(INDEPENDENT)) if succeeded else 0
    _need(independent == 2, "an unrelated path stopped with the credential provider")
    _docker("start", store.name)
    store.locate()
    store.wait()
    _until(
        lambda: _probe(url, bundle, held) == 401,
        TTL + 5,
        "the credential from before the outage did not end",
    )
    source.take()
    _complete(checkout, source, store.login()["client_token"])
    print("observed: outage failed closed, unrelated path continued, a new login recovered")

    return {
        "rotated": True,
        "ttl_seconds": TTL,
        "expired_after_page": 1,
        "revoked": True,
        "suspended": True,
        "alerted": True,
        "recovered": True,
        "transaction_id": revoked,
        "expired_transaction_id": expired,
        "profile": PROFILE,
        "pages": PAGES,
        "expiry_wait_seconds": round(source.expiry_wait, 1),
        "alerts": len(notices),
        "alert_seconds": round(max(expired_alert, revoked_alert), 3),
        "requests_while_suspended": 0,
        "independent_records_during_outage": independent,
    }


def _leaks(store, source, checkout, notices, seal):
    """Reads every surface of the run; (leaked markers, surfaces, characters read)."""

    def files(folder):
        return "".join(
            path.read_bytes().decode(errors="replace")
            for path in sorted(folder.rglob("*"))
            if path.is_file()
        )

    audit = _docker("exec", store.name, "cat", "/openbao/logs/audit.log").stdout
    logs = _docker("logs", store.name)
    surfaces = {
        "histories": "".join(checkout.history),
        "traces": files(checkout.state / "traces"),
        "errors": "".join(store.errors),
        "snapshots and runtime state": files(checkout.state) + files(checkout.archive),
        "definitions": files(checkout.root),
        "alerts": "".join(notice for _, notice, _ in notices),
        "container logs": logs.stdout + logs.stderr + audit,
    }
    for name, text in surfaces.items():
        _need(text, f"nothing was read from {name}")
    _need(SCOPE in audit, "the audit log did not record the reads")
    markers = [*store.secrets, source.canary]
    found = [name for name, text in surfaces.items() for marker in (*markers, seal) if marker in text]
    # The seal key is a setting of the container, as shipped; nothing else may be.
    surfaces["container settings"] = _docker("inspect", store.name).stdout
    found += ["container settings" for marker in markers if marker in surfaces["container settings"]]
    _need(not found, f"a synthetic secret is in: {', '.join(sorted(set(found)))}")
    return len(found), len(surfaces), sum(map(len, surfaces.values()))


def _image():
    """The image the platform pins, pulled now if this guest does not have it."""
    text = (COMPOSE / "services/openbao.yaml").read_text()
    image = re.search(r"(?m)^ *image: (openbao/openbao:\S+@sha256:[0-9a-f]{64})$", text)[1]
    if _docker("image", "inspect", image, check=False).returncode:
        done = subprocess.run(["docker", "pull", "--quiet", image], capture_output=True, timeout=600)
        _need(not done.returncode, "the pinned OpenBao image could not be pulled")
    return image


@contextmanager
def _store(image, temp):
    """The pinned server with the shipped configuration and static seal on an internal network."""
    run = f"netops-credentials-{secrets.token_hex(6)}"
    network, volumes = f"{run}-net", (f"{run}-data", f"{run}-audit")
    config = temp / "config.hcl"  # no secret in it
    shutil.copyfile(COMPOSE / "openbao/config.hcl", config)
    config.chmod(0o644)
    seal = secrets.token_hex(16)  # 32 bytes, as generate-env.sh makes them
    try:
        _docker("network", "create", "--internal", network)
        for volume in volumes:
            _docker("volume", "create", volume)
        _docker(
            *("run", "-d", "--name", run, "--network", network, "--network-alias", "openbao"),
            *("--tmpfs", "/tmp", *SANDBOX, "-e", "OPENBAO_SEAL_KEY"),
            *("-v", f"{config}:/openbao/config/config.hcl:ro"),
            *("-v", f"{volumes[0]}:/openbao/file", "-v", f"{volumes[1]}:/openbao/logs"),
            *("--entrypoint", "bao", image, "server", "-config=/openbao/config/config.hcl"),
            env={"OPENBAO_SEAL_KEY": seal},
        )
        store = Store(run)
        store.locate()
        yield store, seal
    finally:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)
        _docker("rm", "-f", "-v", run, check=False)
        _docker("volume", "rm", "-f", *volumes, check=False)
        _docker("network", "rm", network, check=False)
        left = [
            _docker(*kind, "-q", "--filter", f"name={run}").stdout
            for kind in (("ps", "-a"), ("volume", "ls"), ("network", "ls"))
        ]
        _need(not any(left), "cleanup incomplete; destroy this VM: sh lab/vm.sh down 24.04")


def main():
    _empty_guest()
    image = _image()
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: sys.exit("FAILED: interrupted"))
    notices = []
    with tempfile.TemporaryDirectory(prefix="netops-credentials-") as directory:
        temp = Path(directory)
        with _store(image, temp) as (store, seal):
            source = Source(store)
            store.secrets.append(dataset := f"synthetic-dataset-{secrets.token_hex(16)}")
            store.setup(dataset)
            with (
                https.server(source.handler()) as (url, certificate),
                https.server(_sink(notices)) as (sink, sink_certificate),
            ):
                bundle = temp / "trust.pem"
                bundle.write_bytes(Path(certificate).read_bytes() + Path(sink_certificate).read_bytes())
                # A clean environment: no proxy, netrc, login or setting of this host reaches a run.
                environment = {
                    "PATH": os.environ["PATH"],
                    "HOME": directory,
                    "NETRC": os.devnull,
                    "PYTHONNOUSERSITE": "1",
                    "PYTHONPATH": str(ROOT / "apps/automation"),
                    "REQUESTS_CA_BUNDLE": str(bundle),
                    "NETOPS_API_ALERT_URL": f"{sink}/owners/network",
                }
                checkout = Checkout(temp, url, environment)
                result = _qualify(store, source, checkout, notices, url, str(bundle))
                leaks, surfaces, size = _leaks(store, source, checkout, notices, seal)
    result |= {
        "leaks": leaks,
        "surfaces_searched": surfaces,
        "characters_searched": size,
        "markers_searched": len(store.secrets) + 2,
    }
    publish(result)
    print("CREDENTIALS PASSED", json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
