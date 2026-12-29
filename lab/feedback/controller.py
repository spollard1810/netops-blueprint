"""Disposable lab/vm.sh guest only. The RTE socket is root-equivalent in the guest."""

import base64
import json
import os
import secrets
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from replay import EVENT, FORM, HERE, ROOT, check, docker, map_event, validate

COMPOSE = HERE / "controller.yaml"
PROJECT = "feedback"
# The states AnsibleForms 7.13.0 never changes again (TERMINAL_STATUS). Its others are running, paused and approve.
FINAL = {"success", "warning", "failed", "aborted", "rejected", "abandoned"}
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def compose(*args, stdin=None):
    return docker(
        "compose", "-p", PROJECT, "-f", str(COMPOSE), "--profile", "event", *args, stdin=stdin
    )


def guard():
    if (
        Path("/var/lib/cloud/data/instance-id").read_text().strip() != "netops-24.04"
        or subprocess.check_output(["systemd-detect-virt"], text=True).strip() != "kvm"
        or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
        != "unix:///var/run/docker.sock"
        or os.getenv("DOCKER_HOST")
        or os.getenv("DOCKER_CONTEXT")
        or docker("ps", "-aq")
        or docker("volume", "ls", "--filter", "label=com.docker.compose.project=feedback", "-q")
    ):
        raise SystemExit("Requires an empty disposable lab/vm.sh guest on the designated KVM lab host")


def address():
    container = compose("ps", "-q", "controller")
    ip = docker("inspect", "-f", "{{.NetworkSettings.Networks.feedback_events.IPAddress}}", container)
    return f"http://{ip}:8000/api/v2"


def api(base, path, auth=None, body=None, expected=(200,), *, method=None):
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = auth
    data = json.dumps(body).encode() if body is not None else None
    try:
        request = urllib.request.Request(base + path, data, headers, method=method)
        with HTTP.open(request, timeout=10) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as error:
        status = error.code
        raw = error.read()
    if status not in expected:
        raise AssertionError(f"{path}: HTTP {status}, expected {expected}")
    return json.loads(raw) if raw and status < 300 else None


def ready():
    base = address()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            api(base, "/version")
            return base
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if not compose("ps", "-q", "controller"):
                raise RuntimeError("Controller stopped during startup") from None
            time.sleep(1)
    raise TimeoutError("Controller startup")


def login(base, name, password):
    basic = base64.b64encode(f"{name}:{password}".encode()).decode()
    return "Bearer " + api(base, "/auth/login", "Basic " + basic, {})["token"]


def flow(container, route, data):
    # Loopback only. Never pass the bearer token or job logs back to the caller.
    script = """
    fetch('http://127.0.0.1:1880/' + process.argv[1], {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: process.argv[2],
        signal: AbortSignal.timeout(15000)
    }).then(async r => {
        if (!r.ok) throw Error('Controller request returned ' + r.status);
        console.log(await r.text());
    });
    """
    return json.loads(docker("exec", container, "node", "-e", script, route, json.dumps(data)))


def _fixture(action):
    result = compose(
        "exec",
        "-T",
        "-e",
        f"FEEDBACK_ACTION={action}",
        "netbox",
        "/opt/netbox/venv/bin/python",
        "/opt/netbox/netbox/manage.py",
        "shell",
        "--no-imports",
        stdin=(HERE / "inventory_fixture.py").read_text(),
    )
    return json.loads(result.splitlines()[-1])


def _netdisco():
    compose("up", "-d", "--wait", "--pull", "never", "sightings-db")
    compose("run", "--rm", "--no-deps", "-T", "netdisco")
    grants = (ROOT / "deploy/compose/netdisco/grants.sql").read_text()
    compose(
        "exec",
        "-T",
        "-e",
        "TRACKER_PASSWORD",
        "sightings-db",
        "psql",
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "netdisco",
        "-d",
        "feedback_nd",
        stdin="\\getenv secret TRACKER_PASSWORD\nCREATE ROLE tracker LOGIN PASSWORD :'secret';\n"
        + grants,
    )
    os.environ["NETDISCO_DSN"] = (
        f"postgresql://tracker:{os.environ['TRACKER_PASSWORD']}@sightings-db/feedback_nd"
    )


def _poll(case, change, status="active", port=24):
    # Remove the previous poll before touching the source. Failed refreshes leave no usable evidence.
    path = Path(os.environ["JOB_SCOPE"]) / "sighting.json"
    path.unlink(missing_ok=True)
    compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "netdisco",
        "perl",
        "-",
        case,
        stdin=(HERE / "sightings.pl").read_text(),
    )
    output = compose(
        "exec",
        "-T",
        "-e",
        "NETDISCO_DSN",
        "netbox",
        "/opt/netbox/venv/bin/python",
        "/opt/netbox/netbox/manage.py",
        "shell",
        "--no-imports",
        stdin=(HERE / "endpoint_sync.py").read_text(),
    )
    result = json.loads(output.splitlines()[-1])
    check(
        f"{case}: NetBox status and port",
        (result["status"], result["port"]),
        (status, f"GigabitEthernet1/0/{port}"),
    )
    if change:
        check(f"{case}: endpoint sync {change}", result["counts"][change], 1)
    _job_file(path, json.dumps(result["receipt"]))


def _job_file(path, content):
    path.write_text(content)
    path.chmod(0o400)
    os.chown(path, 1000, 1000)


@contextmanager
def _inventory(scope):
    compose("up", "-d", "--pull", "never", "netbox")
    container = compose("ps", "-q", "netbox")
    ip = docker(
        "inspect", "-f", "{{.NetworkSettings.Networks.feedback_inventory.IPAddress}}", container
    )
    base = f"http://{ip}:8080/api"
    print("Waiting for the empty NetBox to migrate", flush=True)
    _netdisco()
    deadline = time.monotonic() + 480
    while time.monotonic() < deadline:
        try:
            api(base, "/status/", expected=(200, 403))
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if docker("inspect", "-f", "{{.State.Running}}", container) != "true":
                raise RuntimeError("NetBox stopped during startup") from None
            time.sleep(2)
    else:
        raise TimeoutError("NetBox migration")
    target = _fixture("initial")
    _poll("initial", "new")
    auth = target.pop("authorization")
    other = target.pop("other_id")
    port = f"/dcim/interfaces/{target['port_id']}/"
    api(base, f"/dcim/interfaces/{other}/", auth, expected=(404,))
    api(base, port, auth, {"description": "forbidden"}, (403,), method="PATCH")
    check("reader cannot alter port or see adjacent port", api(base, port, auth)["description"], "")
    target.update(api=base, serial="LAB-42", camera_mac="02:00:00:00:01:01")
    _job_file(scope / "authorization", auth)
    _job_file(scope / "scope.json", json.dumps(target))
    # Keep the guest's default deny. Permit only job -> NetBox HTTP and its replies.
    rules = [
        ["-i", "docker0", "-d", ip, "-p", "tcp", "--dport", "8080"],
        [
            "-o",
            "docker0",
            "-s",
            ip,
            "-p",
            "tcp",
            "--sport",
            "8080",
            "-m",
            "conntrack",
            "--ctstate",
            "ESTABLISHED",
        ],
    ]
    installed = []
    try:
        for rule in rules:
            subprocess.run(["iptables", "-I", "DOCKER-USER", *rule, "-j", "ACCEPT"], check=True)
            installed.append(rule)
        yield
    finally:
        for rule in installed:
            subprocess.run(["iptables", "-D", "DOCKER-USER", *rule, "-j", "ACCEPT"], check=True)


def completed(read, job_id, actor, correlation, expected=("discrepancy", False, 120, 110)):
    for _ in range(90):
        job = read(job_id)
        if job["status"] in FINAL:
            break
        time.sleep(1)
    check("authenticated owner", job["user"], actor)
    if expected is None:
        check(f"{correlation}: job {job_id} failed", job["status"], "failed")
        check("no verdict", (job.get("awx_artifacts") or {}).get("endpoint_validation"), None)
        return None
    check(f"job {job_id} status", job["status"], "success")
    artifact = job["result"] if actor == "feedback" else job["awx_artifacts"]["endpoint_validation"]
    validate("artifact", artifact)
    check("correlation preserved", artifact["correlation_id"], correlation)
    poll = json.loads((Path(os.environ["JOB_SCOPE"]) / "sighting.json").read_text())
    check(
        "source port, sighting and collection times preserved",
        (artifact["observed_interface"], artifact["observed_at"], artifact["collected_at"]),
        (poll["port"], poll["observed_at"], poll["collected_at"]),
    )
    check(
        f"{correlation}: {expected[0]} (NetBox {expected[2]}, observed {expected[3]})",
        (
            artifact["outcome"],
            artifact["compliant"],
            artifact["expected_vlan"],
            artifact["observed_vlan"],
        ),
        expected,
    )
    return artifact


def run():
    compose("up", "-d", "--pull", "never", "controller", "receipts")
    base = ready()
    human = login(base, "engineer", os.environ["ENGINEER_PASSWORD"])
    machine = login(base, "feedback", os.environ["EVENT_PASSWORD"])
    params = {k: EVENT["data"][k] for k in ("device_ref", "interface")} | {"correlation_id": "manual-1"}
    launch = {"formName": FORM["name"], "rawFormData": params}
    api(base, "/job", body=launch, expected=(401,))
    api(base, "/job", machine, launch | {"rawFormData": params | {"device_ref": "unlisted"}}, (422,))
    api(base, "/job", human, launch | {"extravars": {"__verbose__": True}}, (403,))
    print("ok   anonymous, wrong target and privileged verbosity refused", flush=True)
    check("no jobs on rejected requests", api(base, "/job", machine)["count"], 0)
    check("manual path has no Node-RED", compose("ps", "-q", "events"), "")
    manual = api(base, "/job", human, launch, (200, 201))["id"]
    first = completed(
        lambda j: api(base, f"/job/{j}?output=false", human), manual, "engineer", "manual-1"
    )
    api(base, f"/job/{manual}", machine, expected=(403,))
    print("ok   machine cannot see engineer job", flush=True)

    os.environ["EVENT_AUTH"] = machine
    compose("up", "-d", "--pull", "never", "events")
    node = compose("ps", "-q", "events")
    db = compose("ps", "-q", "receipts")

    def sql(statement, **params):
        args = [part for k, v in params.items() for part in ("-v", f"{k}={v}")]
        return docker(
            "exec",
            "-i",
            db,
            "psql",
            "-XqAt",
            "-U",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
            *args,
            stdin=statement,
        )

    def reserve(request):
        return sql(
            "INSERT INTO receipt (request_key) VALUES (:'key') ON CONFLICT DO NOTHING RETURNING request_key;",
            key=request["idempotency_key"],
        )

    sql("CREATE TABLE receipt (request_key text PRIMARY KEY, job_id bigint UNIQUE, result jsonb);")
    request = map_event(node, EVENT)
    key = request["idempotency_key"]
    check("claim before HTTP submission", reserve(request), key)
    job_id = flow(node, "submit", request)["id"]
    sql("UPDATE receipt SET job_id=:'job' WHERE request_key=:'key';", job=job_id, key=key)
    check("distinct authenticated jobs", job_id != manual, True)

    def follow(j):
        return flow(node, "follow", {"id": j})

    artifact = completed(follow, job_id, "feedback", EVENT["correlationid"])
    check(
        "both paths agree on the same poll",
        first | {"correlation_id": EVENT["correlationid"], "checked_at": artifact["checked_at"]},
        artifact,
    )
    sql(
        "UPDATE receipt SET result=:'result'::jsonb WHERE job_id=:'job';",
        result=json.dumps(artifact),
        job=job_id,
    )
    api(base, f"/job/{job_id}", human, expected=(403,))
    uncertain = map_event(node, EVENT | {"id": "move-2", "correlationid": "corr-2"})
    check("lost reply scenario reserved", reserve(uncertain), uncertain["idempotency_key"])
    compose("restart", "controller")
    base = ready()
    docker("restart", "-t", "3", node)
    check("duplicate blocked across restarts", reserve(map_event(node, EVENT)), "")
    check("uncertain job held, not resubmitted", reserve(uncertain), "")
    saved = int(sql("SELECT job_id FROM receipt WHERE request_key=:'key';", key=key))
    check("job evidence survived controller restart", follow(saved)["result"], artifact)
    check("one event job", api(base, "/job", machine)["count"], 1)
    check("one human job", api(base, "/job", human)["count"], 1)

    def compare(reference, expected):
        data = launch | {"rawFormData": params | {"correlation_id": reference}}
        job = api(base, "/job", human, data, (200, 201))["id"]
        completed(
            lambda j: api(base, f"/job/{j}?output=false", human), job, "engineer", reference, expected
        )

    _fixture("pending")
    compare("self-merge-denied", ("discrepancy", False, 120, 110))
    _fixture("merge")
    compare("reviewed", ("compliant", True, 110, 110))
    _poll("stale", "changed", "stale")
    compare("switch-stale", ("stale", None, 110, 110))
    _poll("moved", "moved", port=23)
    compare("camera-moved", ("ambiguous", None, 110, 110))
    _poll("changed", "moved")
    compare("observed-change", ("discrepancy", False, 110, 130))
    _poll("ambiguous", "changed", status="conflict")
    compare("two-locations", ("conflicting", None, 110, 110))
    _poll("missing", "missing", "missing")
    compare("camera-missing", ("unknown", None, 110, None))
    _poll("returned", "changed")
    compare("camera-returned", ("compliant", True, 110, 110))
    _fixture("trunk")
    compare("trunk", ("ambiguous", None, 110, 110))
    _fixture("missing")
    compare("no-vlan", None)
    compose("stop", "-t", "3", "netbox")
    compare("offline", None)


def main():
    guard()
    for name in (
        "ROOT_PASSWORD",
        "DB_PASSWORD",
        "ADMIN_PASSWORD",
        "RTE_TOKEN",
        "ENGINEER_PASSWORD",
        "EVENT_PASSWORD",
        "ENCRYPTION_SECRET",
        "ACCESS_TOKEN_SECRET",
        "RECEIPTS_PASSWORD",
        "INVENTORY_PASSWORD",
        "INVENTORY_SECRET",
        "INVENTORY_PEPPER",
        "ND_PASSWORD",
        "TRACKER_PASSWORD",
    ):
        os.environ[name] = secrets.token_hex(32)
    os.environ["SOCKET_GID"] = str(Path("/var/run/docker.sock").stat().st_gid)
    os.environ["POSTGRES_IMAGE"] = yaml.safe_load(
        (ROOT / "deploy/compose/services/postgres.yaml").read_text()
    )["x-pg-image"]
    os.environ["NETDISCO_IMAGE"] = yaml.safe_load(
        (ROOT / "deploy/compose/services/netdisco.yaml").read_text()
    )["x-nd-backend-image"]
    os.environ["CACHE_IMAGE"] = yaml.safe_load(
        (ROOT / "deploy/compose/services/cache.yaml").read_text()
    )["services"]["cache"]["image"]
    os.environ["NODE_IMAGE"] = (
        (ROOT / "deploy/compose/nodered/Dockerfile").read_text().split("FROM ", 1)[1].split()[0]
    )
    with TemporaryDirectory() as temp:
        scope = Path(temp) / "job"
        scope.mkdir()
        scope.chmod(0o755)
        os.environ["JOB_SCOPE"] = str(scope)
        path = Path(temp) / "flows.json"
        path.write_text(
            json.dumps(
                json.loads((HERE / "flows.json").read_text())
                + json.loads((HERE / "controller-flow.json").read_text())
            )
        )
        path.chmod(0o644)
        os.environ["FLOW_FILE"] = str(path)
        try:
            with _inventory(scope):
                run()
        except (
            AssertionError,
            KeyError,
            RuntimeError,
            OSError,
            subprocess.CalledProcessError,
            ValueError,
        ):
            # Private to this throwaway guest. Never forward raw job logs or credentials.
            with open("/root/feedback-diagnostics.log", "w") as log:
                log.write(
                    compose(
                        "logs", "--no-color", "--tail", "120", "controller", "rte", "events", "netbox"
                    )
                )
            raise
        finally:
            compose("down", "--volumes", "--timeout", "4")
    print("CONTROLLER PASSED")


if __name__ == "__main__":
    main()
