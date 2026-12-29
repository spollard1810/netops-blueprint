"""In an empty lab/vm.sh 24.04 guest: python -m lab.feedback.replay IMAGE, with a locally built Ansible Core 2.20.12 image.

No external ports or networks.
"""

import argparse
import json
import os
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from jsonschema import Draft202012Validator, FormatChecker, ValidationError

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCHEMA = json.loads((HERE / "contracts.json").read_text())
FORM = yaml.safe_load((HERE / "form.yml").read_text())
EVIDENCE = yaml.safe_load((HERE / "evidence.yml").read_text())
EVENT = {
    "specversion": "1.0",
    "source": "urn:lab:netdisco",
    "type": "netops.endpoint.location.changed.v1",
    "id": "move-1",
    "correlationid": "corr-1",
    "time": "2026-12-27T15:00:00Z",
    "data": {
        "device_ref": "device-42",
        "interface": "GigabitEthernet1/0/24",
        "vlan": 110,
        "mac_address": "02:00:00:00:01:01",
    },
}


def check(label, actual, expected):
    if actual != expected:
        raise AssertionError(f"{label}: got {actual!r}, expected {expected!r}")
    print(f"ok   {label}", flush=True)


def validate(kind, value):
    schema = {"$defs": SCHEMA["$defs"], "$ref": f"#/$defs/{kind}"}
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)


def docker(*args, stdin=None):
    return subprocess.run(
        ["docker", *args], input=stdin, text=True, stdout=subprocess.PIPE, check=True, timeout=60
    ).stdout.strip()


@contextmanager
def isolated(*args):
    container = docker("run", "--pull=never", "--rm", "--network", "none", "-d", *args)
    try:
        yield container
    finally:
        docker("rm", "-f", container)


def play(image, params, snapshot):
    # Mount only the playbook and the current synthetic sources. No repository, credentials or inventory.
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        (folder / FORM["playbook"]).write_bytes((HERE / "validate_vlan.yml").read_bytes())
        (folder / "source.yml").write_bytes((HERE / "source.yml").read_bytes())
        (folder / "evidence.yml").write_text(yaml.safe_dump(snapshot))
        result = docker(
            "run",
            "--pull=never",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "--user",  # the folder is private to whoever runs this
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "-v",
            f"{folder}:/lab:ro",
            "-e",
            "HOME=/tmp",
            "-e",
            "ANSIBLE_SHOW_CUSTOM_STATS=true",
            "-e",
            "ANSIBLE_NOCOLOR=true",
            "--entrypoint",
            "ansible-playbook",
            image,
            "-i",
            "localhost,",
            f"/lab/{FORM['playbook']}",
            "-e",
            json.dumps(params),
        )
    if not re.search(r"localhost\s+: .*changed=0\s", result):
        raise AssertionError(result)
    stats = json.loads(result.split("CUSTOM STATS:")[-1].split("RUN: ", 1)[1])["endpoint_validation"]
    validate("artifact", stats)
    return stats


def _post(node, route, message, status=200):
    script = """
    const {setTimeout: wait} = require('node:timers/promises');
    (async () => {
      for (let i=0; i<80; i++) {
        const response = await fetch('http://127.0.0.1:1880/' + process.argv[1], {
          method:'POST', headers:{'Content-Type':'application/json'}, body:process.argv[2],
          signal:AbortSignal.timeout(5000)
        }).catch(e => { if (e.cause?.code !== 'ECONNREFUSED') throw e; });
        if (response && response.status !== 404) {
          if (response.status !== Number(process.argv[3])) throw Error(response.status);
          console.log(response.ok ? await response.text() : 'null'); return;
        }
        await wait(250);
      }
      throw Error('Node-RED route did not start');
    })();
    """
    return json.loads(
        docker("exec", node, "node", "-e", script, route, json.dumps(message), str(status))
    )


def map_event(node, event):
    validate("event", event)
    request = _post(node, "replay", event)
    validate("request", request)
    check("operation matches form", request["operation"], FORM["name"])
    return request


def _providers(node, shadow):
    # Equal event IDs on different sources must remain distinct. Only Netdisco can request a job.
    udt = EVENT | {"source": "urn:lab:solarwinds-udt"}
    session = EVENT | {
        "source": "urn:lab:clearpass",
        "type": "netops.endpoint.session.observed.v1",
        "data": {k: v for k, v in EVENT["data"].items() if k != "vlan"}
        | {"method": "MAB", "session_ref": "session-7", "state": "authenticated"},
    }
    for message in (udt, session):
        try:
            validate("event", message)
        except ValidationError:
            _post(node, "replay", message, 403)
        else:
            raise AssertionError("Secondary evidence allowed to trigger a job")
    print("ok   UDT and ClearPass cannot request jobs")

    def compare(label, secondary, outcome, method=None, primary=EVENT):
        validate("event", primary)
        validate("session" if secondary["source"] == session["source"] else "location", secondary)
        pair = {"primary": primary, "secondary": secondary, "checked_at": EVIDENCE["checked_at"]}
        check(
            label,
            _post(node, "compare", pair),
            {
                "primary": primary["source"],
                "primary_id": primary["id"],
                "secondary": secondary["source"],
                "secondary_id": secondary["id"],
                "outcome": outcome,
                "authentication": method,
            },
        )

    def changed(event, **fields):
        return event | {"data": event["data"] | fields}

    if not shadow:
        compare("UDT disabled by default", udt, "disabled")
        compare("ClearPass authenticates this session", session, "authenticated", "MAB")
        compare("closed session", changed(session, state="ended"), "ended")
        compare("wrong session port", changed(session, interface="Gi1/0/13"), "conflict")
        compare("expired session evidence", session | {"time": "2026-12-27T14:50:00Z"}, "stale")
        return
    compare("agreement does not imply independent evidence", udt, "agreement")
    compare("different VLAN", changed(udt, vlan=120), "conflict")
    compare("different switch", changed(udt, device_ref="device-43"), "conflict")
    compare("different port", changed(udt, interface="GigabitEthernet1/0/23"), "conflict")
    compare("different MAC", changed(udt, mac_address="02:00:00:00:01:02"), "unrelated")
    compare("future secondary", udt | {"time": "2026-12-27T15:02:00Z"}, "stale")
    compare("no fallback to fresh UDT", udt, "stale", primary=EVENT | {"time": "2026-12-27T14:50:00Z"})


def _incidents(node):
    alert = {
        "specversion": "1.0",
        "source": "urn:lab:solarwinds",
        "id": EVENT["id"],
        "type": "netops.interface.alert.v1",
        "time": EVENT["time"],
        "data": {
            "device_ref": "device-42",
            "interface": "GigabitEthernet1/0/24",
            "severity": "critical",
            "message": "Interface down",
        },
    }
    checked = EVIDENCE["checked_at"]
    validate("time", checked)
    _post(node, "replay", alert, 403)
    for original, observation, reason in (
        (alert, EVENT, "same_port"),
        (alert, None, "unknown"),
        (alert | {"data": alert["data"] | {"interface": "Gi7"}}, EVENT, "unrelated"),
        (alert | {"data": alert["data"] | {"device_ref": "device-43"}}, EVENT, "unrelated"),
        (alert | {"time": "2026-12-27T14:50:00Z"}, EVENT, "outside_time_window"),
        (alert, EVENT | {"time": "2026-12-27T15:02:00Z"}, "outside_time_window"),
        (alert, EVENT | {"time": "2026-12-27T14:50:00Z"}, "outside_time_window"),
    ):
        validate("alert", original)
        if observation:
            validate("event", observation)
        pair = {"alert": original, "checked_at": checked}
        check(
            f"original alert preserved: {reason}",
            _post(node, "incident", pair | {"observation": observation}),
            pair | {"relation": reason, "context": observation if reason == "same_port" else None},
        )


def replay(image):
    Draft202012Validator.check_schema(SCHEMA)
    for kind, message in [
        ("event", EVENT | {"caller": "admin"}),
        ("event", EVENT | {"data": EVENT["data"] | {"expected_vlan": 110}}),
        ("event", EVENT | {"source": "urn:lab:unknown"}),
        ("location", EVENT | {"source": "urn:lab:unknown"}),
        ("location", EVENT | {"source": "urn:lab:solarwinds-udt", "enabled": True}),
        ("session", EVENT | {"source": "urn:lab:clearpass"}),
        ("event", EVENT | {"data": EVENT["data"] | {"interface": "Ethernet7"}}),
    ]:
        try:
            validate(kind, message)
        except ValidationError:
            continue
        raise AssertionError(f"unexpected event accepted: {message}")
    print("ok   rejected caller, intent, unrecognized source and out-of-scope port")
    fields = {field["name"]: field["values"][0] for field in FORM["fields"] if "values" in field}
    manual = fields | {"correlation_id": "corr-1"}
    first = play(image, manual, EVIDENCE)
    check(
        "manual, Node-RED absent",
        (first["outcome"], first["compliant"], first["expected_vlan"], first["observed_vlan"]),
        ("discrepancy", False, 120, 110),
    )
    node_image = (
        (ROOT / "deploy/compose/nodered/Dockerfile").read_text().split("FROM ", 1)[1].split()[0]
    )
    pg_image = yaml.safe_load((ROOT / "deploy/compose/services/postgres.yaml").read_text())[
        "x-pg-image"
    ]

    def node_red(*options):
        return isolated(
            "--cap-drop",
            "ALL",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            "/data",
            "-e",
            "HOME=/tmp",
            "-v",
            f"{HERE / 'flows.json'}:/replay.json:ro",
            *options,
            "--entrypoint",
            "node",
            node_image,
            "node_modules/node-red/red.js",
            "--userDir",
            "/tmp/flows",
            "/replay.json",
        )

    with node_red("-e", "LAB_UDT_COMPARE=1") as shadow:
        _providers(shadow, True)
    with (
        isolated(
            "--tmpfs",
            "/var/lib/postgresql",
            "--entrypoint",
            "sh",
            pg_image,
            "-ec",
            'export POSTGRES_PASSWORD="$(head -c 32 /dev/urandom | base64)"; exec docker-entrypoint.sh postgres',
        ) as pg,
        node_red() as node,
    ):
        _providers(node, False)
        _incidents(node)

        def sql(statement, **args):
            variables = [part for key, value in args.items() for part in ("-v", f"{key}={value}")]
            return docker(
                "exec",
                "-i",
                pg,
                "psql",
                "-XqAt",
                "-U",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
                *variables,
                stdin=statement,
            )

        def claim(request):
            return sql(
                "INSERT INTO receipt (request_key) VALUES (:'key') ON CONFLICT DO NOTHING RETURNING state;",
                key=request["idempotency_key"],
            )

        request = map_event(node, EVENT)
        check("only approved target fields reach the playbook", request["parameters"], manual)
        conflicting = EVENT | {"data": EVENT["data"] | {"vlan": 120}}
        check("event VLAN cannot change the comparison", map_event(node, conflicting), request)
        docker("exec", pg, "sh", "-ec", "until pg_isready -U postgres -h 127.0.0.1; do sleep 1; done")
        sql(
            "CREATE TABLE receipt (request_key text PRIMARY KEY, state text NOT NULL DEFAULT 'pending', result jsonb);"
        )
        check("claim before launch", claim(request), "pending")
        outcome = play(image, request["parameters"], EVIDENCE)
        check("event and manual evidence match", outcome, first)
        sql(
            "UPDATE receipt SET state='complete', result=:'result'::jsonb WHERE request_key=:'key';",
            key=request["idempotency_key"],
            result=json.dumps(outcome),
        )
        check("duplicate suppressed", claim(request), "")
        pending = map_event(node, EVENT | {"id": "move-2", "correlationid": "corr-2"})
        check("second event reserved before lost reply", claim(pending), "pending")
        docker("restart", "-t", "3", node)
        check("completed event suppressed after Node-RED restart", claim(map_event(node, EVENT)), "")
        check("uncertain submission is not retried", claim(pending), "")
        check(
            "one discrepancy and one pending receipt",
            sql(
                "SELECT string_agg(coalesce(result->>'outcome', state), ',' ORDER BY request_key) FROM receipt;"
            ),
            "discrepancy,pending",
        )

    for label, change, expected in [
        ("matching VLAN", {"vlan": 120}, ("compliant", True)),
        ("stale observation", {"observed_at": "2026-12-27T14:00:00Z"}, ("stale", None)),
        ("future observation", {"observed_at": "2026-12-27T16:00:00Z"}, ("stale", None)),
        ("trunk MAC", {"path": "trunk"}, ("ambiguous", None)),
        ("different endpoint", {"mac": "02:00:00:00:01:02"}, ("ambiguous", None)),
    ]:
        result = play(image, manual, EVIDENCE | {"netdisco": EVIDENCE["netdisco"] | change})
        check(label, (result["outcome"], result["compliant"]), expected)
    for change, expected in [
        ({"conflicting": True, "vlan": 120}, ("conflicting", "multiple_locations")),
        ({"status": "stale", "vlan": 120}, ("stale", "switch_not_reporting")),
        (
            {"status": "missing", "interface": None, "vlan": None, "observed_at": None},
            ("unknown", "mac_absent"),
        ),
    ]:
        result = play(image, manual, EVIDENCE | {"netdisco": EVIDENCE["netdisco"] | change})
        check(
            expected[1], (result["outcome"], result["reason"], result["compliant"]), (*expected, None)
        )
    for label, inputs, evidence in [
        ("missing API evidence", manual, EVIDENCE | {"netdisco": None}),
        ("unmatched device", manual | {"device_ref": "other"}, EVIDENCE),
    ]:
        try:
            play(image, inputs, evidence)
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 2 or "Invalid request or incomplete evidence" not in exc.stdout:
                raise
            print(f"ok   {label} refused")
        else:
            raise AssertionError(f"{label} accepted")


if __name__ == "__main__":
    from lab.recovery_check import (
        _empty_guest,  # controller.py imports this file where the rest of the lab is missing
    )

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="locally built Ansible Core 2.20.12 image")
    args = parser.parse_args()
    _empty_guest()
    version = docker(
        "run",
        "--pull=never",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        "/tmp",
        "-e",
        "HOME=/tmp",
        "--entrypoint",
        "ansible-playbook",
        args.image,
        "--version",
    )
    check("Ansible Core", version.splitlines()[0], "ansible-playbook [core 2.20.12]")
    replay(args.image)
