"""P0 4, 10, 12, 13 and 15 against synthetic loopback destinations only; there is no production writer.

The release gate calls exercise() inside the disposable lab guest with the runner's canonical snapshot and the same
data converted from an alternate source. Each destination is its own HTTPS service with its own identity; the output
layouts and the reviewed foreign keys are in feedback/destinations.json. `python -m lab.release_delivery replay`
is the second writer process that exercise() starts to replay a batch from the durable receipts.
"""

import hashlib
import hmac
import json
import re
import secrets
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from functools import partial
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import quote, unquote

from jsonschema import Draft202012Validator, FormatChecker

from lab.https import server
from netops import api_runtime, api_schema
from netops.api_job import write_snapshot

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "lab/feedback/destinations.json"
VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "examples/canonical.schema.json").read_text(encoding="utf-8")),
    format_checker=FormatChecker(),
)
TIMEOUT = 5
UNMAPPED_VLAN = 4000  # A valid VLAN that the reviewed table does not hold.


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _guard():
    instance = Path("/var/lib/cloud/data/instance-id")
    virtual = subprocess.run(["systemd-detect-virt"], capture_output=True, text=True, timeout=30)
    if instance.read_text().strip() != "netops-24.04" or virtual.stdout.strip() != "kvm":
        raise SystemExit("Use the disposable 24.04 lab VM")


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


class Destination:
    """What one synthetic service holds. It stays up while writer processes come and go."""

    def __init__(self, output):
        self.output = output
        self.token = secrets.token_urlsafe(32)
        self.requests = self.posts = 0
        self.effects, self.receipts, self.state = [], {}, {}
        self.fault = None  # "lost_request" or "lost_ack", for the next accepted write only


class _Handler(BaseHTTPRequestHandler):
    def __init__(self, destination, *args):
        self.destination = destination
        super().__init__(*args)

    def log_message(self, *_args):
        pass

    def _reply(self, status, body=None):
        data = _encode(body)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        self.destination.requests += 1
        offered = self.headers.get("Authorization", "").encode()
        if hmac.compare_digest(offered, f"Bearer {self.destination.token}".encode()):
            return True
        self._reply(401)
        return False

    def _withhold(self):
        # Say nothing until the writer's own timeout has closed the connection.
        self.close_connection = True
        self.connection.settimeout(TIMEOUT + 1)
        try:
            self.connection.recv(1)
        except OSError:
            pass

    def do_GET(self):
        if not self._authorized():
            return
        kind, _, name = self.path[1:].partition("/")
        held = self.destination
        stores = {
            "lookup": held.output.get("lookup", {}).get("table", {}),
            "receipts": held.receipts,
            "state": held.state,
        }
        found = stores.get(kind, {}).get(unquote(name))
        self._reply(404 if found is None else 200, found)

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if not self._authorized():
            return
        held = self.destination
        held.posts += 1
        fault, held.fault = held.fault, None
        if fault == "lost_request":
            self._withhold()
            return
        key = self.headers["Idempotency-Key"]
        digest = hashlib.sha256(data).hexdigest()
        receipt = held.receipts.get(key)
        if receipt is None:
            payload = json.loads(data)
            held.state[str(payload[held.output["key"]])] = payload
            held.effects.append(key)
            receipt = held.receipts[key] = {"key": key, "sha256": digest}
        elif receipt["sha256"] != digest:
            self._reply(409)
            return
        if fault == "lost_ack":
            self._withhold()
            return
        self._reply(200, receipt)


class Client:
    """One identity at one loopback destination."""

    def __init__(self, url, certificate, token):
        _require(re.fullmatch(r"https://127\.0\.0\.1:[0-9]{1,5}", url), "only loopback destinations")
        self.url, self.token = url, token
        context = ssl.create_default_context(cafile=certificate)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
        )

    def call(self, method, path, data=None, key=None):
        """(status, body); a response that does not arrive in time raises TimeoutError."""
        headers = {"Authorization": f"Bearer {self.token}"}
        if key:
            headers |= {"Idempotency-Key": key, "Content-Type": "application/json"}
        request = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=TIMEOUT) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            error.close()
            return error.code, None


def deliver(event, ledger, client, name, output, record):
    """Take one canonical record to one destination and say what happened.

    The intent is stored before anything is sent. A pending intent is never resent before the destination's
    receipt and resulting state have been asked for.
    """
    if not VALIDATOR.is_valid(record):
        event("output", "rejected", code="schema_invalid", destination=name)
        return "rejected"
    source = record["source"]
    label = {"record": source["record_id"], "destination": name}
    business = {field: api_schema.value(record, path) for field, path in output["fields"].items()}
    if None in business.values():
        event("output", "rejected", code="mapping_invalid", **label)
        return "rejected"
    key = _digest([name, source["id"], record["transaction_id"], source["record_id"]])
    stored = ledger / f"{key}.json"
    if stored.exists():
        intent = json.loads(stored.read_text(encoding="utf-8"))
        _require(intent["source_sha256"] == _digest(business), "one idempotency key, two contents")
        if intent["state"] == "complete":
            event("replay", **label)
            return "skipped"
        payload = intent["payload"]
        status, receipt = client.call("GET", f"/receipts/{key}")
        found, state = client.call("GET", f"/state/{quote(str(payload[output['key']]), safe='')}")
        event("replay", status=status, **label)
        if status == 200:
            _require(
                receipt == {"key": key, "sha256": _digest(payload)}, "receipt differs from the intent"
            )
            _require(found == 200 and state == payload, "resulting state differs from the intent")
            write_snapshot(intent | {"state": "complete"}, stored)
            event("failure_handling", **label)
            event("receipt", status=status, **label)
            event("downstream_execution", status=found, **label)
            return "reconciled"
        _require(status == 404, "the receipt could not be queried")
        _require(found == 404, "state exists or is unavailable without a receipt; reconcile manually")
        event("failure_handling", **label)
    else:
        payload = dict(business)
        lookup = output.get("lookup")
        if lookup:
            value = str(api_schema.value(record, lookup["source"]))
            status, found = client.call("GET", f"/lookup/{quote(value, safe='')}")
            if status != 200:
                _require(status == 404, "the reviewed lookup could not be queried")
                event("output", "rejected", code="relationship_missing", status=status, **label)
                event("failure_handling", code="relationship_missing", **label)
                return "refused"
            payload[lookup["field"]] = found
        intent = {"source_sha256": _digest(business), "payload": payload, "state": "pending"}
        write_snapshot(intent, stored)
    event("output", **label)
    try:
        status, receipt = client.call("POST", "/records", _encode(payload), key)
    except TimeoutError:
        event("receipt", "uncertain", code="timeout", **label)
        event("downstream_execution", "uncertain", code="timeout", **label)
        return "uncertain"
    _require(
        status == 200 and receipt == {"key": key, "sha256": _digest(payload)}, "no matching receipt"
    )
    found, state = client.call("GET", f"/state/{quote(str(payload[output['key']]), safe='')}")
    _require(found == 200 and state == payload, "resulting state differs from the intent")
    write_snapshot(intent | {"state": "complete"}, stored)
    event("receipt", status=status, **label)
    event("downstream_execution", status=found, **label)
    return "complete"


def _untraced(*_args, **_kwargs):
    """Alternate-source records belong to another transaction than the traced one."""


@contextmanager
def _destinations(layouts):
    """(services by name, how a writer process reaches each) while the block runs."""
    with ExitStack() as stack:
        services, endpoints = {}, {}
        for name, layout in layouts.items():
            services[name] = Destination(layout)
            url, certificate = stack.enter_context(server(partial(_Handler, services[name])))
            endpoints[name] = {"url": url, "certificate": certificate, "token": services[name].token}
        yield services, endpoints


def _config():
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    _require(config["format"] == 1, "unknown destination definitions")
    return config


def _check_sources(records, alternate):
    for batch in (records, alternate):
        _require(
            batch and all(map(VALIDATOR.is_valid, batch)), "sources must hold valid canonical records"
        )
        _require(len({record["transaction_id"] for record in batch}) == 1, "one transaction per source")
        identities = {record["source"]["record_id"] for record in batch}
        _require(len(identities) == len(batch), "record identities repeat")
    _require(len(records) == len(alternate), "sources differ in record count")
    first, second = (
        {(record["source"]["id"], record["mapping"]["id"]) for record in batch}
        for batch in (records, alternate)
    )
    _require(not first & second, "the alternate records must come from another source or mapping")


def _invalid(record):
    version, typed = deepcopy(record), deepcopy(record)
    version["schema_version"] = "2.0"
    typed["vlan"]["id"] = str(typed["vlan"]["id"])
    return version, typed


def _replay(job):
    """The second writer process: all it knows of earlier deliveries is what is on disk."""
    directory, records = Path(job["directory"]), job["records"]
    outputs = _config()["outputs"]
    clients = {name: Client(**endpoint) for name, endpoint in job["endpoints"].items()}
    with api_runtime.Run(
        directory, job["definition"], job["profile"], transaction_id=records[0]["transaction_id"]
    ) as run:
        return {
            name: [
                deliver(run.event, directory / "delivery", client, name, outputs[name], record)
                for record in records
            ]
            for name, client in clients.items()
        }


def exercise(directory: Path, definition: dict, profile: dict, records: list, alternate: list) -> dict:
    """Run every delivery case and return safe facts; any unmet expectation raises."""
    _guard()
    directory = Path(directory).resolve()
    _check_sources(records, alternate)
    config = _config()
    outputs, swap = config["outputs"], config["replacement"]
    replaced, new = swap["replaces"], swap["id"]
    layouts = outputs | {new: swap["output"]}
    (kept,) = (name for name in outputs if name != replaced)
    lookup = outputs[kept]["lookup"]
    _require(str(UNMAPPED_VLAN) not in lookup["table"], "the refusal case needs an unmapped VLAN")
    first, count = records[0], len(records)
    transaction = first["transaction_id"]
    ledger, other_ledger = directory / "delivery", directory / "delivery-alternate"
    open_run = partial(api_runtime.Run, directory, definition, profile, transaction_id=transaction)

    with _destinations(layouts) as (held, endpoints), _destinations(layouts) as (shadow, others):
        clients = {name: Client(**endpoint) for name, endpoint in endpoints.items()}

        def send(event, name, record):
            return deliver(event, ledger, clients[name], name, layouts[name], record)

        with open_run() as run:
            # Each identity writes its own destination only.
            for name, stranger in ((kept, replaced), (replaced, kept)):
                intruder = Client(**endpoints[name] | {"token": endpoints[stranger]["token"]})
                status, _ = intruder.call("POST", "/records", b"{}", "0" * 64)
                _require(status == 401 and not held[name].effects, "another identity could write")
            before = sum(service.requests for service in held.values())
            for invalid in _invalid(first):
                for name in outputs:
                    _require(send(run.event, name, invalid) == "rejected", "invalid record accepted")
            _require(
                sum(service.requests for service in held.values()) == before,
                "an invalid record reached a writer",
            )
            unmapped = deepcopy(first)
            unmapped["vlan"]["id"] = UNMAPPED_VLAN
            _require(send(run.event, kept, unmapped) == "refused", "unknown foreign key accepted")
            _require(not held[kept].posts, "a refused lookup still wrote")
            _require(
                all(send(run.event, kept, record) == "complete" for record in records),
                "delivery failed",
            )
            held[replaced].fault = "lost_ack"
            _require(send(run.event, replaced, first) == "uncertain", "lost receipt went unnoticed")

        # The interrupted batch is replayed whole by a process that shares only the disk.
        job = {
            "directory": str(directory),
            "definition": definition,
            "profile": profile,
            "records": records,
            "endpoints": {name: endpoints[name] for name in (kept, replaced)},
        }
        child = subprocess.run(
            [sys.executable, "-m", "lab.release_delivery", "replay"],
            input=json.dumps(job),
            capture_output=True,
            text=True,
            cwd=ROOT,
            timeout=120,
        )
        _require(child.returncode == 0, "the replay process failed")
        _require(
            json.loads(child.stdout)
            == {kept: ["skipped"] * count, replaced: ["reconciled"] + ["complete"] * (count - 1)},
            "replay did not follow the stored receipts",
        )
        duplicates = sum(
            max(held[name].posts, len(held[name].effects)) - count for name in (kept, replaced)
        )
        _require(duplicates == 0, "replay repeated a delivery")

        # The destination itself also honors the key: a repeat changes nothing, other content conflicts.
        key = held[kept].effects[0]
        entity = api_schema.value(first, outputs[kept]["fields"][outputs[kept]["key"]])
        payload = held[kept].state[str(entity)]
        status, _ = clients[kept].call("POST", "/records", _encode(payload), key)
        _require(status == 200 and len(held[kept].effects) == count, "a repeated key took effect")
        changed = payload | {lookup["field"]: 0}
        status, _ = clients[kept].call("POST", "/records", _encode(changed), key)
        _require(status == 409 and held[kept].state[str(entity)] == payload, "a key was reused")

        # Replace one output only. Its first request is lost before the destination sees it.
        frozen = {name: (held[name].posts, deepcopy(held[name].state)) for name in outputs}
        held[new].fault = "lost_request"
        with open_run() as run:
            _require(send(run.event, new, first) == "uncertain", "lost request went unnoticed")
            _require(not held[new].effects, "a lost request took effect")
            _require(
                all(send(run.event, new, record) == "complete" for record in records),
                "replacement delivery failed",
            )
            _require(
                all(send(run.event, kept, record) == "skipped" for record in records),
                "a successful destination was written again",
            )
        _require(len(held[new].effects) == count, "replacement effects differ from the records")
        _require(held[new].posts == count + 1, "the lost request was not resent exactly once")
        _require(
            frozen == {name: (held[name].posts, held[name].state) for name in outputs},
            "replacing one output changed another",
        )

        # The alternate source, through the same definitions, must leave identical destinations.
        for name, layout in layouts.items():
            client = Client(**others[name])
            _require(
                all(
                    deliver(_untraced, other_ledger, client, name, layout, record) == "complete"
                    for record in alternate
                ),
                "alternate source delivery failed",
            )
            _require(
                len(held[name].state) == count and shadow[name].state == held[name].state,
                "outputs differ between sources",
            )

        seen = {
            (event["stage"], event["outcome"], event.get("destination"))
            for event in api_runtime.trace(directory, transaction)
        }
        expected = {
            (stage, "succeeded", name)
            for stage in ("output", "receipt", "downstream_execution")
            for name in layouts
        } | {
            ("output", "rejected", kept),
            ("replay", "succeeded", kept),
            ("receipt", "uncertain", replaced),
            ("receipt", "uncertain", new),
            ("failure_handling", "succeeded", kept),
            ("failure_handling", "succeeded", replaced),
            ("failure_handling", "succeeded", new),
        }
        _require(expected <= seen, "the trace lacks delivery evidence")
        stored = "".join(
            path.read_text(encoding="utf-8")
            for path in (
                directory / "traces" / f"{transaction}.jsonl",
                *ledger.iterdir(),
                *other_ledger.iterdir(),
            )
        )
        _require(
            not any(service.token in stored for service in (*held.values(), *shadow.values())),
            "a destination identity was stored",
        )
        return {
            "delivered": sum(len(held[name].state) == count for name in outputs),
            "lookup_refused": True,
            "replay_duplicates": duplicates,
            "output_swap": True,
            "transaction_id": transaction,
        }


def main():
    if sys.argv[1:] != ["replay"]:
        raise SystemExit("usage: python -m lab.release_delivery replay (started by exercise())")
    _guard()
    print(json.dumps(_replay(json.load(sys.stdin))))


if __name__ == "__main__":
    main()
