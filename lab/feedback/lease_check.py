"""Qualify short-lived OpenBao credentials on synthetic data, in an empty lab/vm.sh guest only.

    python3 -m lab.feedback.lease_check    # with packages/inventory installed, see docs/code-map.md

Uses the images and configuration pinned in deploy/compose and the bao CLI in the OpenBao image. A server and a client
container share one internal Docker network; nothing is published or installed. The seal is replaced by a one-share key
that, like every OpenBao token, stays in this process's memory and reaches bao only on stdin or in its environment. The
keys it resolves are used by the SolarWinds connector against the lab's SWIS over TLS on the guest's loopback. The
health page runs on the guest's network but listens on loopback only, and its one Teams alert goes to a sink there.
What is and is not proven: docs/code-map.md.

OpenBao: https://openbao.org/docs/auth/approle/ https://openbao.org/docs/concepts/tokens/
https://openbao.org/docs/api/system/unseal/ https://openbao.org/docs/commands/
"""

import base64
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import requests

from connectors.solarwinds.connector import Client
from lab import https
from lab.recovery_check import _empty_guest
from lab.swis import Orion, handler
from tools.setup import upkeep

COMPOSE = Path(__file__).resolve().parents[2] / "deploy/compose"
HEALTH = "http://127.0.0.1:8083"  # where upkeep.report() sends
SANDBOX = (
    *("--pull", "never", "--read-only", "--cap-drop", "ALL"),
    *("--security-opt", "no-new-privileges", "--log-driver", "local"),
)
TTL, MAX_TTL = 5, 10  # seconds: the reader's lease, and the longest renewal can stretch it
PAGES, PAGE = 4, 500  # the simulator answers at most 500 rows, the connector's own page size
COUNT = "SELECT COUNT(NodeID) AS Total FROM Orion.Nodes"
NEXT = f"SELECT TOP {PAGE} N.NodeID FROM Orion.Nodes N WHERE N.NodeID > @cursor ORDER BY N.NodeID"
# init and unseal wait on raft, which outlasts the 3s the client container gives every other call
RAFT_TIMEOUT = "30s"  # under _docker's own 60s


def _need(condition, what):
    if not condition:
        raise SystemExit(f"FAILED: {what}")


def _docker(*args, data=None, env=None, check=True):
    done = subprocess.run(
        ["docker", *args],
        input=data,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        timeout=60,
    )
    # Never the output: it may hold a credential.
    _need(not check or not done.returncode, f"docker {args[0]} exited {done.returncode}")
    return done


def _image(service, repository):
    """The image a shipped service pins, already pulled."""
    text = (COMPOSE / f"services/{service}.yaml").read_text()
    image = re.search(rf"(?m)^ *image: ({repository}:\S+@sha256:[0-9a-f]{{64}})$", text)[1]
    _need(
        not _docker("image", "inspect", image, check=False).returncode,
        f"pull the pinned image in this guest first: docker pull {image}",
    )
    return image


class Bao:
    """The bao CLI in the client container."""

    def __init__(self, client):
        self.client = client
        self.secrets = []  # every synthetic secret; none may show up on any surface read at the end
        self.errors = []  # what the CLI said when it failed

    def __call__(self, *args, token="", body=None, timeout=None):
        """(outcome, answer): ok, denied, refused, sealed, unreachable or error."""
        override = ("-e", f"BAO_CLIENT_TIMEOUT={timeout}") if timeout else ()
        done = _docker(
            *("exec", "-i", "-e", "BAO_TOKEN", *override, self.client, "bao", *args),
            data=body if body is None or isinstance(body, str) else json.dumps(body),
            env={"BAO_TOKEN": token},  # always set, so none of the host's is ever passed on
            check=False,
        )
        if not done.returncode:
            text = done.stdout.strip()
            return "ok", json.loads(text) if text.startswith("{") else text
        said = done.stdout + done.stderr
        self.errors.append(said)
        if "Code: 403" in said:
            return "denied", None
        if "Code: 400" in said:
            return "refused", None
        if "Code: 503" in said and "sealed" in said.lower():
            return "sealed", None
        if "dial tcp" in said or "context deadline exceeded" in said:
            return "unreachable", None
        return "error", None

    def ok(self, *args, **kwargs):
        outcome, answer = self(*args, **kwargs)
        _need(outcome == "ok", f"bao {' '.join(args)}: {outcome}")
        return answer


def _secret_id(bao, operator, role):
    path = f"auth/approle/role/{role}/secret-id"
    data = bao.ok("write", "-f", "-format=json", path, token=operator)["data"]
    bao.secrets.append(data["secret_id"])
    return data


def _login_body(bao, operator, role):
    """A role ID and a new single-use secret ID, and that secret ID's accessor."""
    path = f"auth/approle/role/{role}/role-id"
    role_id = bao.ok("read", "-format=json", path, token=operator)["data"]["role_id"]
    bao.secrets.append(role_id)
    issued = _secret_id(bao, operator, role)
    body = {"role_id": role_id, "secret_id": issued["secret_id"]}
    return body, issued["secret_id_accessor"]


def _login(bao, operator, role):
    body, _ = _login_body(bao, operator, role)
    auth = bao.ok("write", "-format=json", "auth/approle/login", "-", body=body)["auth"]
    bao.secrets.append(auth["client_token"])
    return auth


def _read(bao, token, path):
    outcome, answer = bao("read", "-format=json", path, token=token)
    return outcome, answer["data"]["data"]["api_key"] if outcome == "ok" else None


def _write(bao, token, path, value):
    body = {"data": {"api_key": value}}
    return bao("write", "-format=json", path, "-", token=token, body=body)[0]


def _wait(client, query=""):
    """Without a query only an unsealed, active server answers 200."""
    url = f"http://openbao:8200/v1/sys/health{query}"
    for _ in range(100):
        probe = _docker("exec", client, "wget", "-q", "-O", "/dev/null", url, check=False)
        if not probe.returncode:
            return
        time.sleep(0.1)
    raise SystemExit("FAILED: OpenBao did not answer")


def _until(moment):
    time.sleep(max(0, moment - time.monotonic()))


def _count(source):
    return source.query(COUNT)[0]["Total"]


@contextmanager
def _swis():
    """The lab's SWIS over TLS on loopback: (accepted Authorization values, received ones, Basic login)."""
    orion = Orion()
    orion.nodes = [{"NodeID": number} for number in range(1, PAGES * PAGE + 1)]
    login = {"username": "lab", "password": f"synthetic-{secrets.token_hex(16)}"}
    pair = f"{login['username']}:{login['password']}".encode()
    accepted, seen = {"Basic " + base64.b64encode(pair).decode()}, []

    class Recording(handler(orion, accepted)):
        def do_POST(self):
            seen.append(self.headers.get("Authorization"))
            super().do_POST()

    with https.server(Recording) as (url, certificate):
        # Nothing of this host may steer the connector: no SWIS setting, proxy or netrc login.
        for name in list(os.environ):
            if name.upper().startswith("SWIS_") or name.upper().endswith("_PROXY"):
                del os.environ[name]
        os.environ.update(
            SWIS_URL=url,
            SWIS_USER=login["username"],
            SWIS_PASSWORD=login["password"],
            REQUESTS_CA_BUNDLE=certificate,
            NETRC=os.devnull,
        )
        yield accepted, seen, login


@contextmanager
def _health(name, image, temp):
    """The shipped health page and its Teams alert, both on loopback: (its token, the notifications sent)."""
    received = []

    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    # Shipped gatus.yaml, listening on loopback; its checks of the other services give way to one of itself
    # (Gatus refuses to start with none).
    config, web = re.subn(
        r"(?m)^web:\n  port: 8080$",
        "web:\n  address: 127.0.0.1\n  port: 8083",
        (COMPOSE / "gatus.yaml").read_text(),
    )
    config, checks = re.subn(
        r"(?ms)^endpoints:\n.*\Z",
        f"endpoints:\n  - {{name: Self, url: {HEALTH}/health, conditions: ['[STATUS] == 200']}}\n",
        config,
    )
    _need(web == checks == 1, "gatus.yaml no longer has the expected web and endpoints blocks")
    path = Path(temp) / "gatus.yaml"  # no secret in it
    path.write_text(config)
    path.chmod(0o644)
    token = secrets.token_hex(16)
    with HTTPServer(("127.0.0.1", 0), Sink) as sink:
        threading.Thread(target=sink.serve_forever, args=(0.05,), daemon=True).start()
        try:
            _docker(
                *("run", "-d", "--name", name, "--network", "host", *SANDBOX),
                *("-v", f"{path}:/config/config.yaml:ro"),
                *("-e", "HEALTH_TOKEN", "-e", "ALERT_TEAMS_URL", "-e", "ALERT_SMTP_PORT"),
                image,
                env={
                    "HEALTH_TOKEN": token,
                    "ALERT_TEAMS_URL": f"http://127.0.0.1:{sink.server_port}/",
                    "ALERT_SMTP_PORT": "25",
                },
            )
            for _ in range(100):
                try:
                    if requests.get(f"{HEALTH}/health", timeout=1).ok:
                        break
                except requests.RequestException:
                    pass
                time.sleep(0.1)
            else:
                raise SystemExit("FAILED: the health page did not answer")
            # There is no installation to read it from.
            with patch.object(upkeep, "settings", {"HEALTH_TOKEN": token}):
                yield token, received
        finally:
            sink.shutdown()


def _qualify(run, server, client, health, health_token, notices, accepted, seen, login):
    bao = Bao(client)
    bao.secrets += [login["password"], *(value.split()[1] for value in accepted)]
    listening = "?uninitcode=200&sealedcode=200&standbyok=true"
    _wait(client, listening)
    init = ("operator", "init", "-key-shares=1", "-key-threshold=1", "-format=json")
    made = bao.ok(*init, timeout=RAFT_TIMEOUT)
    unseal, root = {"key": made["unseal_keys_b64"][0]}, made["root_token"]
    bao.secrets += [unseal["key"], made["unseal_keys_hex"][0], root]
    bao.ok("write", "-format=json", "sys/unseal", "-", body=unseal, timeout=RAFT_TIMEOUT)
    _wait(client)

    # One mount, two AppRole profiles and one operator per run. The root token ends with the setup.
    reader, writer = f"{run}-reader", f"{run}-writer"
    source, other = f"{run}/data/source/profile", f"{run}/data/other/profile"
    bao.ok("secrets", "enable", f"-path={run}", "kv-v2", token=root)
    bao.ok("auth", "enable", "approle", token=root)
    operator_policy = 'path "auth/token/revoke-accessor" { capabilities = ["update"] }\n'
    for role, ttl, max_ttl, policy in (
        (
            reader,
            TTL,
            MAX_TTL,
            f'path "{run}/data/source/*" {{ capabilities = ["read"] }}\n'
            'path "auth/token/renew-self" { capabilities = ["update"] }\n',
        ),
        (writer, 30, 60, f'path "{run}/data/source/*" {{ capabilities = ["create", "update"] }}\n'),
    ):
        base = f"auth/approle/role/{role}"
        bao.ok("policy", "write", role, "-", token=root, body=policy)
        settings = {
            "token_policies": role,
            "token_no_default_policy": True,
            "token_ttl": f"{ttl}s",
            "token_max_ttl": f"{max_ttl}s",
            "secret_id_ttl": "60s",
            "secret_id_num_uses": 1,
        }
        bao.ok("write", base, "-", token=root, body=settings)
        operator_policy += (
            f'path "{base}/role-id" {{ capabilities = ["read"] }}\n'
            f'path "{base}/secret-id" {{ capabilities = ["update"] }}\n'
            f'path "{base}/secret-id-accessor/destroy" {{ capabilities = ["update"] }}\n'
        )
    bao.ok("policy", "write", f"{run}-operator", "-", token=root, body=operator_policy)
    operator = bao.ok(
        *("token", "create", "-orphan", "-no-default-policy", f"-policy={run}-operator"),
        *("-ttl=5m", "-format=json"),
        token=root,
    )["auth"]["client_token"]
    bao.secrets.append(operator)
    first, second, foreign = (f"synthetic-{secrets.token_hex(16)}" for _ in range(3))
    bao.secrets += [first, second, foreign]
    _need(_write(bao, root, other, foreign) == "ok", "seeding the other scope")
    bao.ok("token", "revoke", "-self", token=root)
    _need(_read(bao, root, other)[0] == "denied", "the root token still works")

    # Separate reader and writer, rotation and wrong scope. The resolved key is what signs in to SWIS.
    write_token = _login(bao, operator, writer)["client_token"]
    _need(_write(bao, write_token, source, first) == "ok", "writer cannot write its scope")
    accepted.add(f"Bearer {first}")
    read_token = _login(bao, operator, reader)["client_token"]
    outcome, value = _read(bao, read_token, source)
    _need((outcome, value) == ("ok", first), "reader cannot read its scope")
    held = Client({"key": value})  # a consumer that keeps the key it resolved
    _need(_count(held) == PAGES * PAGE, "SWIS did not take the resolved key")
    _need(_count(Client(login)) == PAGES * PAGE, "no Basic login to fall back to")

    # SWIS retires the old key and the writer stores the new one. Same server, URL and reader token.
    accepted.remove(f"Bearer {first}")
    accepted.add(f"Bearer {second}")
    _need(_write(bao, write_token, source, second) == "ok", "writer cannot rotate")
    sent = len(seen)
    try:
        _count(held)
    except ValueError as error:
        _need("refused the API key" in str(error), "old key failed, but not as a refused key")
        refusal = "".join(traceback.format_exception(error))
    else:
        raise SystemExit("FAILED: SWIS took the old key after rotation")
    outcome, value = _read(bao, read_token, source)
    _need((outcome, value) == ("ok", second), "rotated value not served")
    fresh = Client({"key": value})
    _need(fresh.url == held.url and _count(fresh) == PAGES * PAGE, "SWIS did not take the new key")
    _need(seen[sent:] == [f"Bearer {first}", f"Bearer {second}"], "another request or login was used")
    print("observed: old key refused, no Basic fallback; a fresh read worked without a redeploy")
    _need(_read(bao, read_token, other)[0] == "denied", "reader read another scope")
    _need(_write(bao, read_token, source, first) == "denied", "reader wrote")
    _need(_read(bao, write_token, source)[0] == "denied", "writer read")
    _need(_write(bao, write_token, other, first) == "denied", "writer wrote another scope")
    _need(_read(bao, read_token, source) == ("ok", second), "denials left the reader broken")
    print("observed: reader and writer are separate; wrong scope and wrong verb denied")

    # A paginated poll of SWIS: every page resolves the key again. `pages` holds the last NodeID of each.
    pages = []

    def page(token):
        outcome, value = _read(bao, token, source)
        if outcome == "ok":  # no key, no client: given none it would use SWIS_USER and SWIS_PASSWORD
            cursor = pages[-1] if pages else 0
            rows = Client({"key": value}).query(NEXT, cursor=cursor)
            wanted = list(range(cursor + 1, cursor + PAGE + 1))
            _need([row["NodeID"] for row in rows] == wanted, "wrong page")
            pages.append(cursor + PAGE)
        return outcome

    def stopped(token, outcome, done):
        """The read failed as `outcome`, nothing reached SWIS and the checkpoint stayed."""
        sent = len(seen)
        return page(token) == outcome and len(seen) == sent and len(pages) == done

    def renew(token):
        outcome, answer = bao("token", "renew", "-format=json", token=token)
        return outcome, answer["auth"]["lease_duration"] if outcome == "ok" else None

    auth = _login(bao, operator, reader)
    start, token = time.monotonic(), auth["client_token"]
    _need(auth["lease_duration"] == TTL and auth["renewable"], "lease is not short and renewable")
    print(f"observed: profile {reader} issued a {TTL}s renewable lease, maximum {MAX_TTL}s")
    _need(page(token) == "ok", "page 1")
    _until(start + 2)
    _need(renew(token) == ("ok", TTL), "renewal within the maximum")
    _until(start + TTL + 0.5)
    _need(page(token) == "ok", "page 2, after the first lease ended")
    outcome, left = renew(token)
    _need(outcome == "ok" and left < TTL, "renewal not capped by the maximum")
    _until(start + MAX_TTL + 1)
    _need(renew(token)[0] == "denied", "renewed past the maximum")
    _need(stopped(token, "denied", 2), "expired token still collects")
    print(f"observed: renewal capped, then refused; poll stopped incomplete at 2/{PAGES}")

    # Revocation: the live token by its accessor, and a secret ID that was issued but not used.
    auth = _login(bao, operator, reader)
    token = auth["client_token"]
    _need(page(token) == "ok", "page 3, resumed from the checkpoint with a fresh token")
    pending, accessor = _login_body(bao, operator, reader)
    bao.ok(
        "write",
        "auth/token/revoke-accessor",
        "-",
        token=operator,
        body={"accessor": auth["accessor"]},
    )
    bao.ok(
        "write",
        f"auth/approle/role/{reader}/secret-id-accessor/destroy",
        "-",
        token=operator,
        body={"secret_id_accessor": accessor},
    )
    _need(stopped(token, "denied", 3), "revoked token still collects")
    _need(renew(token)[0] == "denied", "revoked token renewed")
    _need(bao("write", "auth/approle/login", "-", body=pending)[0] == "refused", "revoked login")
    print(f"observed: revoked token and login refused; poll stopped incomplete at 3/{PAGES}")

    # The owner alert, once contained. No shipped code reports a refused read: these calls are the drill's own. What
    # carries them is shipped: upkeep's report(), and the Upkeep/Jobs row and Teams alert of gatus.yaml.
    reason = f"{reader}: page 4 refused, token revoked, transaction {run}, stopped at 3/{PAGES}"
    upkeep.report("jobs", reason)  # the health page has sent its alert when it answers
    upkeep.report("jobs", reason)
    _need(len(notices) == 1, f"{len(notices)} notifications for two reports of one failure")
    notice = notices[0]
    _need("Upkeep/Jobs" in notice and "health page" in notice, "the notification names no row or place")
    status = requests.get(f"{HEALTH}/api/v1/endpoints/upkeep_jobs/statuses", timeout=20).text
    _need(json.loads(status)["results"][-1]["errors"] == [reason], "the health page lacks the reason")
    wanted = {"profile": reader, "stage": "page 4", "transaction": run}
    missing = ", ".join(name for name, word in wanted.items() if word not in notice) or "nothing"
    print("observed: one Teams alert for two reports, naming Upkeep/Jobs; the page holds the reason")
    print(f"observed: not in the alert itself: {missing}")

    # A failed login must not echo what was offered.
    marker = f"synthetic-{secrets.token_hex(16)}"
    bao.secrets.append(marker)
    bad = {"role_id": pending["role_id"], "secret_id": marker}
    _need(bao("write", "auth/approle/login", "-", body=bad)[0] == "refused", "bad login accepted")

    # Outage, restart sealed, recovery with a fresh token from the same checkpoint.
    token = _login(bao, operator, reader)["client_token"]
    pending, _ = _login_body(bao, operator, reader)
    _docker("stop", server)
    _need(stopped(token, "unreachable", 3), "collected during the outage")
    _need(bao("write", "auth/approle/login", "-", body=pending)[0] == "unreachable", "outage login")
    _need(_count(Client(login)) == PAGES * PAGE, "a login not from OpenBao stopped with it")
    print("observed: in the outage the poll sent nothing; a login not from OpenBao still worked")
    _docker("start", server)
    _wait(client, listening)
    _need(stopped(token, "sealed", 3), "sealed store served a read")
    bao.ok("write", "-format=json", "sys/unseal", "-", body=unseal, timeout=RAFT_TIMEOUT)
    _wait(client)
    _need(page(_login(bao, operator, reader)["client_token"]) == "ok", "recovery")
    _need(len(pages) == PAGES, "poll did not complete")
    print(f"observed: outage and sealed store failed closed; a fresh token finished {PAGES}/{PAGES}")

    # Redaction, on everything OpenBao and Docker kept. The audit log must hold the reads, or this proves nothing.
    audit = _docker("exec", server, "cat", "/openbao/logs/audit.log").stdout
    _need(source in audit, "the audit log did not record the reads")
    surfaces = {"audit log": audit, "CLI errors": "".join(bao.errors), "connector refusal": refusal}
    surfaces |= {"owner alert": "".join(notices), "health page": status}
    for name in (server, client, health):
        done = _docker("logs", name)
        surfaces[f"log of {name}"] = done.stdout + done.stderr
    # Not the health container's: its token is a setting there, as shipped.
    surfaces["container settings"] = _docker("inspect", server, client).stdout
    bao.secrets.append(health_token)
    for name, text in surfaces.items():
        _need(not any(value in text for value in bao.secrets), f"a synthetic secret is in {name}")
    print("observed: no synthetic secret in logs, errors, alert or OpenBao's container settings")


def main():
    _empty_guest()
    image = _image("openbao", "openbao/openbao")
    gatus = _image("health", "twinproduction/gatus")
    config, removed = re.subn(
        r'(?ms)^seal "static" \{.*?^\}\n', "", (COMPOSE / "openbao/config.hcl").read_text()
    )
    _need(removed == 1, "openbao/config.hcl no longer has the expected seal block")

    run = f"netops-lease-{secrets.token_hex(6)}"
    server, client, health = f"{run}-server", f"{run}-client", f"{run}-health"
    network = f"{run}-net"
    volumes = (f"{run}-data", f"{run}-audit")
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: sys.exit("FAILED: interrupted"))
    with tempfile.TemporaryDirectory(prefix=f"{run}-") as temp:
        path = Path(temp) / "config.hcl"  # no secret in it
        path.write_text(config)
        path.chmod(0o644)
        common = ("--network", network, "--tmpfs", "/tmp", *SANDBOX)
        try:
            _docker("network", "create", "--internal", network)
            for volume in volumes:
                _docker("volume", "create", volume)
            _docker(
                *("run", "-d", "--name", server, "--network-alias", "openbao", *common),
                *("-v", f"{path}:/openbao/config/config.hcl:ro"),
                *("-v", f"{volumes[0]}:/openbao/file", "-v", f"{volumes[1]}:/openbao/logs"),
                *("--entrypoint", "bao", image, "server", "-config=/openbao/config/config.hcl"),
            )
            _docker(
                *("run", "-d", "--name", client, *common),
                *("-e", "BAO_ADDR=http://openbao:8200"),
                *("-e", "BAO_CLIENT_TIMEOUT=3s", "-e", "BAO_MAX_RETRIES=0"),
                *("--entrypoint", "sleep", image, "300"),
            )
            # _swis first: it drops any proxy setting.
            with _swis() as swis, _health(health, gatus, temp) as alerting:
                _qualify(run, server, client, health, *alerting, *swis)
        finally:
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(number, signal.SIG_IGN)
            _docker("rm", "-f", "-v", server, client, health, check=False)
            _docker("volume", "rm", "-f", *volumes, check=False)
            _docker("network", "rm", network, check=False)
            left = [
                _docker(*kind, "-q", "--filter", f"name={run}").stdout
                for kind in (("ps", "-a"), ("volume", "ls"), ("network", "ls"))
            ]
            _need(not any(left), "cleanup incomplete; destroy this VM: sh lab/vm.sh down 24.04")
    print("LEASE CHECK PASSED (OpenBao, simulated SWIS, loopback alert sink; it signs off no P0 item)")


if __name__ == "__main__":
    main()
