"""Two differently shaped synthetic sources, one canonical record, two destinations with their own receipts.

Run from the repository root in an empty disposable 24.04 lab VM that already holds the pinned images:
python3 -m lab.feedback.mapping_check. No external ports or networks.
"""

import json
import os
import subprocess
import time
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml
from jsonschema import Draft202012Validator, FormatChecker, ValidationError

from connectors.solarwinds.connector import Client, collect_nodes
from lab.feedback.replay import _post, check, docker, isolated
from lab.recovery_check import _empty_guest
from lab.swis import simulator

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCHEMA = json.loads((ROOT / "examples/canonical.schema.json").read_text())
CANONICAL = json.loads((ROOT / "examples/canonical.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
TRACE_SCHEMA = json.loads((HERE / "trace.schema.json").read_text())
TRACE_VALIDATOR = Draft202012Validator(TRACE_SCHEMA, format_checker=FormatChecker())
CANARY = "synthetic-canary-do-not-forward"
ENVELOPE = {
    "transaction_id": CANONICAL["transaction_id"],
    "collected_at": CANONICAL["collected_at"],
}
SOURCE_A = ENVELOPE | {
    "row": {
        "NodeID": "1001",
        "Caption": " synthetic-sw1 ",
        "IPAddress": "192.0.2.10",
        "MACAddress": "02-00-00-00-01-01",
        "VlanID": "110",
        "Location": "synthetic-site",
        "Seen": "2026-12-27T15:00:00Z",
    }
}
SOURCE_B = ENVELOPE | {
    "row": {
        "key": "1001",
        "details": {
            "name": "synthetic-sw1",
            "management": "192.0.2.10",
            "mac": "02:00:00:00:01:01",
            "vlan": 110,
            "site": "synthetic-site",
            "seen": "2026-12-27T15:00:00Z",
        },
    }
}
CANONICAL_B = CANONICAL | {
    "source": CANONICAL["source"] | {"id": "synthetic-api-b", "origin": "urn:synthetic:api-b"},
    "mapping": CANONICAL["mapping"] | {"id": "synthetic-api-b-input"},
}
ASSET = {"name": "synthetic-sw1", "address": "192.0.2.10", "site_id": 42}
REPORT = {"hostname": "synthetic-sw1", "vlan": 110}


@contextmanager
def _node_red(image, flows):
    # Every call starts a fresh Node-RED that imports exactly these definitions.
    with TemporaryDirectory() as temp:
        flow = Path(temp) / "flows.json"
        flow.write_text(json.dumps(flows))
        # The container's uid 1000 reads this one mounted file, whatever the caller's umask.
        flow.chmod(0o644)
        with isolated(
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            "/data",
            "-e",
            "HOME=/tmp",
            "-v",
            f"{flow}:/replay.json:ro",
            "-v",
            f"{HERE / 'settings.js'}:/settings.js:ro",
            "--entrypoint",
            "node",
            image,
            "node_modules/node-red/red.js",
            "--userDir",
            "/tmp/flows",
            "--settings",
            "/settings.js",
            "/replay.json",
        ) as node:
            yield node


def _reasons(record):
    # Built from schema field names and fixed words only: validator messages quote input values.
    errors = list(VALIDATOR.iter_errors(record))
    mistyped = {tuple(error.absolute_path) for error in errors if error.validator == "type"}
    reasons = set()
    for error in errors:
        path = tuple(error.absolute_path)
        field = "".join(f"/{part}" for part in path)
        if error.validator == "required":
            missing = (name for name in error.validator_value if name not in error.instance)
            reasons.update(f"missing {field}/{name}" for name in missing)
        elif error.instance is None:
            reasons.add(f"null {field}")
        elif error.validator == "type":
            reasons.add(f"type {field}")
        elif path not in mistyped:
            reasons.add(f"invalid {field}")
    return sorted(reasons)


def _fields(value, path=""):
    if not isinstance(value, dict):
        return {path}
    return {field for key, child in value.items() for field in _fields(child, f"{path}/{key}")}


def _lost_fields(record, baseline):
    # The schema accepts an absent optional field, so compare a valid record with the reviewed one.
    VALIDATOR.validate(record)
    lost = sorted(_fields(baseline) - _fields(record))
    for field in lost:
        print(f"WARN optional field lost: {field}")
    return lost


def _status_and_body(node, route, message):
    # _post discards error bodies. Call only after the route has answered once.
    script = """
    fetch('http://127.0.0.1:1880/' + process.argv[1], {
      method:'POST', headers:{'Content-Type':'application/json'}, body:process.argv[2],
      signal:AbortSignal.timeout(5000)
    }).then(async r => console.log(r.status, await r.text()));
    """
    return docker("exec", node, "node", "-e", script, route, json.dumps(message))


def _source_a(node, **changes):
    message = deepcopy(SOURCE_A)
    for field, value in changes.items():
        if value is None:
            del message["row"][field]
        else:
            message["row"][field] = value
    return _post(node, "source-a", message)


def _sources(node):
    record = _source_a(node, synthetic_canary=CANARY)
    VALIDATOR.validate(record)
    check("source A maps to the canonical record without the unknown field", record, CANONICAL)
    check("unknown addition is not reported as loss", _lost_fields(record, CANONICAL), [])

    message = deepcopy(SOURCE_B)
    message["row"]["details"]["synthetic_canary"] = CANARY
    other = _post(node, "source-b", message)
    VALIDATOR.validate(other)
    check("source B gives the same business fields with its own provenance", other, CANONICAL_B)

    without_site = _source_a(node, Location=None)
    VALIDATOR.validate(without_site)
    check(
        "absent Location drops the optional site",
        without_site,
        {key: value for key, value in CANONICAL.items() if key != "site"},
    )
    check("lost Location is reported", _lost_fields(without_site, CANONICAL), ["/site/name"])
    endpoint_only = _source_a(node, IPAddress=None, EndpointIP="192.0.2.99")
    VALIDATOR.validate(endpoint_only)
    check(
        "an endpoint IP is not taken as the management address",
        endpoint_only,
        CANONICAL | {"device": {"name": "synthetic-sw1"}},
    )
    check(
        "lost IPAddress is reported although both outputs accept the record",
        _lost_fields(endpoint_only, CANONICAL),
        ["/device/management_ip"],
    )
    check(
        "neither destination receives the endpoint IP",
        [_post(node, "asset", endpoint_only), _post(node, "report", endpoint_only)],
        [{"name": "synthetic-sw1", "site_id": 42}, REPORT],
    )

    unknown_site = CANONICAL | {"site": {"name": "synthetic-unknown-site"}}
    for label, value in (("absent", without_site), ("unknown", unknown_site)):
        _post(node, "asset", value, 422)
        print(f"ok   asset refuses {label} site")

    echo = CANONICAL | {"site": {"name": CANARY}, "synthetic_canary": CANARY}
    check(
        "HTTP 422 payload carries only its fixed reason",
        _status_and_body(node, "asset", echo),
        '422 {"error":"unknown_site"}',
    )


@contextmanager
def _stage(history, context, name, destination=None, mapping=None):
    # One stage history record for work this driver has just done. Nothing is recorded if it raises.
    started = datetime.now(UTC)
    clock = time.monotonic_ns()
    entry = context | {"span_id": token_hex(8), "stage": name, "outcome": "succeeded", "retry_count": 0}
    if destination:
        entry["destination"] = f"urn:lab:{destination}"
    if mapping:
        entry["revisions"] = entry["revisions"] | {"mapping": mapping}
    yield entry
    entry["time"] = started.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    entry["duration_ms"] = (time.monotonic_ns() - clock) // 1_000_000
    history.append(entry)


def _untraced(*_args, **_kwargs):
    return nullcontext({})


def _receipt(record, destination, state):
    operation = f"urn:lab:{record['source']['id']}:{record['transaction_id']}:{destination}.deliver"
    return {"operation_key": operation, "state": state}


def _collect(trace, location):
    """Read the synthetic source via SWIS. Return its disposable key only for the trace leak check."""
    profile = {"name": "synthetic-swis-reader", "revision": "1.0"}
    with simulator() as (source, env), patch.dict(os.environ, env, clear=True):
        source.nodes = [
            SOURCE_A["row"] | {"NodeID": 1001, "Location": location, "synthetic_canary": CANARY}
        ]
        with trace("authentication") as entry:
            client = Client({"key": source.key})
            count = client.query("SELECT COUNT(NodeID) AS Total FROM Orion.Nodes")
            check("authenticated synthetic source", count, [{"Total": 1}])
            entry |= {"profile": profile, "http": {"method": "POST", "status_code": 200}}
        with trace("collection") as entry:
            paths = [name for name in SOURCE_A["row"] if name != "NodeID"]
            (row,) = collect_nodes(client.query, paths)
            entry["profile"] = profile
        with trace("normalization"):
            row["NodeID"] = str(row["NodeID"])
        return row, source.key


def _correlated(history, markers):
    for entry in history:
        TRACE_VALIDATOR.validate(entry)
    check(
        "one transaction and correlation ID across the failure and its replay",
        len({(entry["transaction_id"], entry["correlation_id"]) for entry in history}),
        1,
    )
    check(
        "observed receipt, rejection and replay stages in order",
        [
            (
                entry["stage"],
                entry.get("destination", "").removeprefix("urn:lab:"),
                entry["outcome"],
                entry.get("receipt", {}).get("state"),
            )
            for entry in history
        ],
        [
            ("authentication", "", "succeeded", None),
            ("collection", "", "succeeded", None),
            ("normalization", "", "succeeded", None),
            ("mapping", "", "succeeded", None),
            ("validation", "", "succeeded", None),
            ("mapping", "report", "succeeded", None),
            ("receipt", "report", "succeeded", "pending"),
            ("downstream_execution", "report", "succeeded", "pending"),
            ("receipt", "report", "succeeded", "complete"),
            ("mapping", "asset", "rejected", None),
            ("failure_handling", "asset", "succeeded", None),
            ("ingress", "", "succeeded", None),
            ("authentication", "", "succeeded", None),
            ("collection", "", "succeeded", None),
            ("normalization", "", "succeeded", None),
            ("mapping", "", "succeeded", None),
            ("validation", "", "succeeded", None),
            ("downstream_execution", "report", "skipped", "complete"),
            ("mapping", "asset", "succeeded", None),
            ("receipt", "asset", "succeeded", "pending"),
            ("downstream_execution", "asset", "uncertain", "pending"),
            ("downstream_execution", "asset", "skipped", "pending"),
            ("reconciliation", "asset", "succeeded", "pending"),
            ("receipt", "asset", "succeeded", "complete"),
            ("downstream_execution", "asset", "skipped", "complete"),
            ("replay", "asset", "succeeded", None),
        ],
    )
    spans = {(entry["trace_id"], entry["span_id"]) for entry in history}
    check(
        "every parent is a recorded stage of the same trace",
        [
            entry["span_id"]
            for entry in history
            if entry["parent_span_id"] and (entry["trace_id"], entry["parent_span_id"]) not in spans
        ],
        [],
    )
    rejected = [entry for entry in history if entry["outcome"] == "rejected"]
    check(
        "the failed transaction stopped at the asset mapping",
        [(e["destination"], e["error"]["code"], e["http"]["status_code"]) for e in rejected],
        [("urn:lab:asset", "relationship_missing", 422)],
    )
    check(
        "replay links the rejected stage",
        history[-1]["links"],
        [{"relation": "replay_of", **{key: rejected[0][key] for key in ("trace_id", "span_id")}}],
    )
    exported = "\n".join(json.dumps(entry, separators=(",", ":")) for entry in history)
    check(
        "source markers absent from the exported stage history",
        any(m in exported for m in markers),
        False,
    )
    print(exported)


def _replay(node, pg):
    revision = sha256((HERE / "outbound.json").read_bytes()).hexdigest()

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

    docker("exec", pg, "sh", "-ec", "until pg_isready -U postgres -h 127.0.0.1; do sleep 1; done")
    # delivery stands in for the destinations. It has no unique key, so a repeated effect would show.
    sql(
        "CREATE TABLE receipt (destination text, source text, transaction_id text, state text NOT NULL,"
        " PRIMARY KEY (destination, source, transaction_id));"
        "CREATE TABLE delivery (destination text, source text, transaction_id text, payload jsonb);"
    )
    where = "destination=:'destination' AND source=:'source' AND transaction_id=:'txn'"

    def key(record, destination):
        return {
            "destination": destination,
            "source": record["source"]["id"],
            "txn": record["transaction_id"],
        }

    def state(record, destination):
        return sql(f"SELECT state FROM receipt WHERE {where};", **key(record, destination))

    def effects(record, destination):
        rows = sql(f"SELECT payload FROM delivery WHERE {where};", **key(record, destination))
        return [json.loads(row) for row in rows.splitlines()]

    def complete(record, destination, trace=_untraced):
        with trace("receipt", destination) as entry:
            sql(f"UPDATE receipt SET state='complete' WHERE {where};", **key(record, destination))
            entry["receipt"] = _receipt(record, destination, "complete")

    def dispatch(record, destination, status=200, lose_ack=False, trace=_untraced, retries=0):
        VALIDATOR.validate(record)
        before = state(record, destination)
        if before not in ("", "failed"):
            with trace("downstream_execution", destination) as entry:
                entry |= {"outcome": "skipped", "receipt": _receipt(record, destination, before)}
            return before
        with trace("mapping", destination, mapping=revision) as entry:
            payload = _post(node, destination, record, status)
            entry |= {"http": {"method": "POST", "status_code": status}, "retry_count": retries}
            if status != 200:
                entry |= {"outcome": "rejected", "error": {"code": "relationship_missing"}}
        # Claim before the effect. Only a definite failure may be claimed again.
        with trace("receipt" if status == 200 else "failure_handling", destination) as entry:
            claimed = sql(
                "INSERT INTO receipt VALUES (:'destination', :'source', :'txn', :'state')"
                " ON CONFLICT (destination, source, transaction_id)"
                " DO UPDATE SET state=EXCLUDED.state WHERE receipt.state='failed' RETURNING state;",
                state="pending" if status == 200 else "failed",
                **key(record, destination),
            )
            if status == 200:
                entry["receipt"] = _receipt(record, destination, claimed)
            else:
                # Trace 1.0 has no failed receipt state. Record the handling, not a fictional absent row.
                check(
                    "failed receipt stored without delivery",
                    (claimed, effects(record, destination)),
                    ("failed", []),
                )
        if claimed != "pending":
            return claimed
        with trace("downstream_execution", destination) as entry:
            sql(
                "INSERT INTO delivery VALUES (:'destination', :'source', :'txn', :'payload'::jsonb);",
                payload=json.dumps(payload),
                **key(record, destination),
            )
            entry["receipt"] = _receipt(record, destination, "pending")
            if lose_ack:
                # The driver withholds the acknowledgement: no timeout or connection error happened.
                entry |= {"outcome": "uncertain", "error": {"code": "internal"}}
        if lose_ack:
            return "unacknowledged"
        complete(record, destination, trace)
        return "complete"

    rejected = [
        (
            "lost Caption",
            _source_a(node, Caption=None, synthetic_canary=CANARY),
            "missing /device/name",
        ),
        (
            "invalid IP",
            _source_a(node, IPAddress="999.0.2.10", synthetic_canary=CANARY),
            "invalid /device/management_ip",
        ),
        (
            "unsupported schema version",
            CANONICAL | {"schema_version": "2.0"},
            "invalid /schema_version",
        ),
    ]
    for field, value, reason in (
        ("name", None, "null /device/name"),
        ("name", 17, "type /device/name"),
        ("management", None, "null /device/management_ip"),
        ("management", 3221225994, "type /device/management_ip"),
        ("mac", None, "null /endpoint/mac/addr"),
        ("mac", 17, "type /endpoint/mac/addr"),
        ("vlan", None, "null /vlan/id"),
        ("vlan", "110", "type /vlan/id"),
    ):
        message = deepcopy(SOURCE_B)
        message["row"]["details"] |= {field: value, "synthetic_canary": CANARY}
        rejected.append((f"{field}={value!r}", _post(node, "source-b", message), reason))
    for label, invalid, reason in rejected:
        reasons = _reasons(invalid)
        check(f"{label} reason", reasons, [reason])
        check(f"{label} canary absent", CANARY in json.dumps([invalid, reasons]), False)
        for destination in ("asset", "report"):
            try:
                dispatch(invalid, destination)
            except ValidationError:
                continue
            raise AssertionError(f"{label} reached {destination}")
        check(
            f"{label} rejected by the schema before either output",
            sql("SELECT (SELECT count(*) FROM receipt) + (SELECT count(*) FROM delivery);"),
            "0",
        )

    history = []
    context = {
        "schema_version": "1.0",
        "transaction_id": CANONICAL["transaction_id"],
        "correlation_id": f"mapping-{token_hex(8)}",
        "trace_id": token_hex(16),
        "parent_span_id": None,
        "source": f"urn:lab:{CANONICAL['source']['id']}",
        "record": {"entity": "device", "key": CANONICAL["source"]["record_id"]},
        "revisions": {
            "code": sha256(Path(__file__).read_bytes()).hexdigest(),
            "data_schema": CANONICAL["schema_version"],
        },
    }
    markers = [CANARY]

    def mapped(trace, site):
        row, marker = _collect(trace, site)
        markers.append(marker)
        with trace("mapping", mapping=CANONICAL["mapping"]["version"]) as entry:
            record = _post(node, "source-a", ENVELOPE | {"row": row})
            entry["http"] = {"method": "POST", "status_code": 200}
        with trace("validation"):
            VALIDATOR.validate(record)
            check("record belongs to the traced source", record["source"], CANONICAL["source"])
            check(
                "transaction propagated through input",
                record["transaction_id"],
                context["transaction_id"],
            )
        return record

    with _stage(history, context, "ingress") as first:
        traced = partial(_stage, history, context | {"parent_span_id": first["span_id"]})
        broken = mapped(traced, "synthetic-unknown-site")
        check("report delivered for unknown site", dispatch(broken, "report", trace=traced), "complete")
        check(
            "asset fails for unknown site",
            dispatch(broken, "asset", status=422, trace=traced),
            "failed",
        )
        check("report effect", effects(broken, "report"), [REPORT])

    rejection = next(entry for entry in history if entry["outcome"] == "rejected")
    context |= {"trace_id": token_hex(16)}
    with _stage(history, context, "replay", "asset") as root:
        root["links"] = [
            {
                "relation": "replay_of",
                "trace_id": rejection["trace_id"],
                "span_id": rejection["span_id"],
            }
        ]
        traced = partial(_stage, history, context | {"parent_span_id": root["span_id"]})
        # Remediation changes only the upstream site; the transaction ID stays.
        fixed = mapped(traced, SOURCE_A["row"]["Location"])
        check("same transaction after remediation", fixed["transaction_id"], broken["transaction_id"])
        check(
            "receipts before replay",
            (state(fixed, "report"), state(fixed, "asset")),
            ("complete", "failed"),
        )
        check("report payload unchanged", [_post(node, "report", fixed)], effects(fixed, "report"))
        check("report is not redelivered", dispatch(fixed, "report", trace=traced), "complete")
        check(
            "asset acknowledgement lost",
            dispatch(fixed, "asset", lose_ack=True, trace=traced, retries=1),
            "unacknowledged",
        )
        check("uncertain asset is not resent", dispatch(fixed, "asset", trace=traced), "pending")
        with traced("reconciliation", "asset") as entry:
            check("actual asset effect found", effects(fixed, "asset"), [ASSET])
            entry["receipt"] = _receipt(fixed, "asset", state(fixed, "asset"))
        complete(fixed, "asset", traced)
        check("reconciled asset is not resent", dispatch(fixed, "asset", trace=traced), "complete")
    _correlated(history, markers)
    check(
        "one effect per destination",
        sql(
            "SELECT string_agg(destination || ':' || n, ',' ORDER BY destination)"
            " FROM (SELECT destination, count(*) AS n FROM delivery GROUP BY destination) AS rows;"
        ),
        "asset:1,report:1",
    )
    check("report effect after replay", effects(fixed, "report"), [REPORT])

    # One batch: rejected rows around a valid, unrelated one.
    message = deepcopy(SOURCE_B) | {"transaction_id": "019b731c-8a21-7f32-b482-123456789abd"}
    message["row"]["key"] = "1002"
    message["row"]["details"] |= {
        "name": "synthetic-sw2",
        "management": "192.0.2.11",
        "mac": "02:00:00:00:01:02",
        "synthetic_canary": CANARY,
    }
    independent = _post(node, "source-b", message)
    outcomes = []
    for record in (rejected[0][1], independent, rejected[-1][1]):
        for destination in ("asset", "report"):
            try:
                outcomes.append(dispatch(record, destination))
            except ValidationError:
                outcomes.append("rejected")
    check(
        "only the valid row of a mixed batch is delivered",
        outcomes,
        ["rejected", "rejected", "complete", "complete", "rejected", "rejected"],
    )
    check(
        "independent row effects",
        [effects(independent, "asset"), effects(independent, "report")],
        [
            [{"name": "synthetic-sw2", "address": "192.0.2.11", "site_id": 42}],
            [{"hostname": "synthetic-sw2", "vlan": 110}],
        ],
    )
    stored = sql(
        "SELECT string_agg(entry, ' ') FROM (SELECT receipt::text AS entry FROM receipt"
        " UNION ALL SELECT delivery::text FROM delivery) AS entries;"
    )
    check("canary absent from receipt and delivery stores", CANARY in stored, False)


def _no_canary_export(node):
    definitions = docker(
        "exec", node, "sh", "-ec", "cat /replay.json; find /tmp/flows -type f -exec cat {} +"
    )
    check("canary absent from imported definitions and Node-RED files", CANARY in definitions, False)


def _remapped(flows, node_id, old, new):
    changed = deepcopy(flows)
    rule = next(node for node in changed if node["id"] == node_id)["rules"][0]
    rule["to"] = rule["to"].replace(old, new)
    return changed


def _refused(label, record):
    try:
        VALIDATOR.validate(record)
    except ValidationError:
        print(f"ok   {label} rejected by the schema")
    else:
        raise AssertionError(f"{label} accepted")


def _source_rename(image, flows):
    renamed = deepcopy(SOURCE_A)
    renamed["row"]["DisplayName"] = renamed["row"].pop("Caption")
    changed = _remapped(flows, "e1a0000000000002", "payload.row.Caption", "payload.row.DisplayName")
    with _node_red(image, changed) as node:
        record = _post(node, "source-a", renamed)
        VALIDATOR.validate(record)
        check("renamed source field maps to the same canonical record", record, CANONICAL)
        _refused("old field name after the rename", _post(node, "source-a", SOURCE_A))
    with _node_red(image, flows) as node:
        record = _post(node, "source-a", SOURCE_A)
        VALIDATOR.validate(record)
        check("rollback restores the original mapping", record, CANONICAL)
        _refused("new field name after rollback", _post(node, "source-a", renamed))


def _report_replacement(image, flows):
    changed = _remapped(
        flows,
        "f2b0000000000002",
        '"hostname":payload.device.name,"vlan":payload.vlan.id',
        '"host":payload.device.name,"vlan_id":payload.vlan.id',
    )
    check(
        "only the report layout definition changed",
        [new["id"] for old, new in zip(flows, changed, strict=True) if old != new],
        ["f2b0000000000002"],
    )
    with _node_red(image, changed) as node:
        check("source A payload unchanged", _post(node, "source-a", SOURCE_A), CANONICAL)
        check("source B payload unchanged", _post(node, "source-b", SOURCE_B), CANONICAL_B)
        check("asset payload unchanged", _post(node, "asset", CANONICAL), ASSET)
        check(
            "report uses the replacement layout",
            _post(node, "report", CANONICAL),
            {"host": "synthetic-sw1", "vlan_id": 110},
        )


def _no_canary(*containers):
    for container in containers:
        logs = subprocess.run(
            ["docker", "logs", container],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=60,
        ).stdout
        if CANARY in logs:
            raise AssertionError("Unselected source value found in container logs")
    print("ok   unselected source value absent from container logs")


def main():
    _empty_guest()
    Draft202012Validator.check_schema(SCHEMA)
    Draft202012Validator.check_schema(TRACE_SCHEMA)
    node_image = (
        (ROOT / "deploy/compose/nodered/Dockerfile").read_text().split("FROM ", 1)[1].split()[0]
    )
    pg_image = yaml.safe_load((ROOT / "deploy/compose/services/postgres.yaml").read_text())[
        "x-pg-image"
    ]
    flows = [
        node
        for name in ("inbound.json", "outbound.json")
        for node in json.loads((HERE / name).read_text())
    ]
    # tmpfs covers each image-declared volume, so no anonymous volume is ever created.
    with (
        isolated(
            "--tmpfs",
            "/var/lib/postgresql",
            "--entrypoint",
            "sh",
            pg_image,
            "-ec",
            'export POSTGRES_PASSWORD="$(head -c 32 /dev/urandom | base64)"; '
            "exec docker-entrypoint.sh postgres",
        ) as pg,
        _node_red(node_image, flows) as node,
    ):
        _sources(node)
        _replay(node, pg)
        _no_canary_export(node)
        _no_canary(node, pg)
    _source_rename(node_image, flows)
    _report_replacement(node_image, flows)
    _empty_guest()
    print("MAPPING PASSED")


if __name__ == "__main__":
    main()
