"""Two paginated HTTPS sources on loopback, using only the definition downloaded from the editor."""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from contextlib import chdir, contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import yaml

from lab.https import server
from lab.release_evidence import publish
from netops import api_job, api_mapping, api_runtime, api_schema

ROOT = Path(__file__).resolve().parents[1]
EXPORT = Path.home() / "browser-export"
PROFILE = "inventory_read"
NAME = "approved_lab"


def require(condition, message):
    if not condition:
        raise ValueError(message)


@contextmanager
def source():
    payload = json.loads((ROOT / "examples/api/sample.json").read_bytes())
    token = secrets.token_urlsafe(32)
    state = {"rows": payload["data"]["devices"], "version": "2.0", "requests": []}

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if self.headers.get_all("Authorization") != ["Bearer " + token]:
                self.send_error(401)
                return
            if path not in ("/devices", "/assets") or query not in ("", "page=2"):
                self.send_error(404)
                return
            state["requests"].append(self.path)
            rows = state["rows"]
            page = rows[1:] if query else rows[:1]
            if path == "/assets":
                answer = {"inventory": [{"details": row} for row in page]}
            else:
                answer = {"data": {"devices": page}}
            data = json.dumps(answer).encode()
            self.send_response(200)
            if not query and len(rows) > 1:
                self.send_header("Link", f'<{path}?page=2>; rel="next"')
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-API-Version", state["version"])
            self.end_headers()
            self.wfile.write(data)

    with server(Endpoint) as (url, ca):
        os.environ.update(NETOPS_API_TOKEN=token, REQUESTS_CA_BUNDLE=ca)
        try:
            yield (
                state,
                {
                    "id": PROFILE,
                    "url": url,
                    "path": "/devices",
                    "timeout": 10,
                    "rate": 2,
                    "max_pages": 3,
                    "api_version": "2.0",
                    "management_sources": ["IPAddress"],
                    "owner": "synthetic-network",
                    "auth": "bearer",
                    "query": {},
                    "headers": {},
                },
            )
        finally:
            del os.environ["NETOPS_API_TOKEN"], os.environ["REQUESTS_CA_BUNDLE"]


def browser():
    run_browser(EXPORT, os.environ["NETOPS_GATE_RESULT"])


def run_browser(directory, result):
    with source() as (state, profile):
        (directory / "automation").mkdir(mode=0o700, parents=True)
        (directory / "automation/api-profiles.json").write_text(json.dumps({PROFILE: profile}))
        env = dict(
            os.environ,
            NETOPS_BROWSER_DIR=str(directory),
            NETOPS_EDITOR_PYTHON=sys.executable,
            NETOPS_GATE_RESULT=str(result),
        )
        subprocess.run(
            [str(Path.home() / ".local/bin/python"), "-m", "lab.release_browser"],
            env=env,
            check=True,
            timeout=1820,
        )
        require(state["requests"] == ["/devices", "/devices?page=2"], "authorized browser pagination")


def repeat_browser(temp):
    # Same clock and same guest as the subsequent Gitea review, without replacing the transferred artifacts.
    run_browser(temp, temp / "repeat.json")
    for name in ("approved_lab.json", "renamed.json"):
        require(
            (temp / name).read_bytes() == (EXPORT / name).read_bytes(),
            "clean instance exported a different mapping",
        )


def enroll(definition, profile):
    integration = definition["id"]
    operation = "api_" + integration
    path = Path("inventory/integrations") / (integration + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(definition))
    Path("automation/api-profiles.json").write_text(json.dumps({profile["id"]: profile}))
    proposal = api_job.proposal(definition)
    if integration == NAME:
        original = (EXPORT / "proposal.yml").read_text()
        approved = json.loads((EXPORT / "automation/api-profiles.json").read_bytes())[PROFILE]
        require(approved | {"url": profile["url"]} == profile, "synthetic source scope changed")
        require(
            proposal == original.replace(api_job.digest(approved), api_job.digest(profile)),
            "exported proposal changed",
        )
    jobs, grants = yaml.safe_load_all(proposal)
    require(list(jobs["jobs"]) == [operation], "unexpected operation")
    for name, data in [("catalog", jobs), ("secrets", grants)]:
        Path("automation/" + name + ".yml").write_text(yaml.safe_dump(data))
    return api_job.load(integration)


def drift(definition, state, output):
    before = output.read_bytes()
    first, second = state["rows"]
    for label, bad in [("required", {"Caption": None}), ("type", {"VlanID": "10"})]:
        state["rows"] = [first, second | bad]
        require(api_job.run(NAME, output) != 0 and output.read_bytes() == before, label)
    state["rows"] = [first]
    require(
        api_job.run(NAME, output) != 0 and output.read_bytes() == before,
        "truncated source replaced snapshot",
    )
    state["rows"] = [first, second]
    state["version"] = "3.0"
    try:
        failed = api_job.run(NAME, output) != 0
    except ValueError as exc:
        failed = "version" in str(exc).lower()
    require(failed and output.read_bytes() == before, "API version drift accepted")
    state["version"] = "2.0"
    missing = dict(first)
    del missing["EndpointIP"]
    checked = deepcopy(definition)
    checked["mappings"].append(
        {
            "source": "EndpointIP",
            "destination": "endpoint.ip.addr",
            "transforms": [{"name": "validate_ip"}],
        }
    )
    converted = api_mapping.convert(
        checked, [{"data": {"devices": [missing, second | {"Extra": "ignored"}]}}]
    )
    require(
        not converted["errors"]
        and len(converted["records"]) == 2
        and any("EndpointIP" in warning for warning in converted["warnings"]),
        "optional loss not detected",
    )
    require("ignored" not in json.dumps(converted["records"]), "unknown addition mapped")
    evidence = output.parent / "quality"
    rejected = [
        folder
        for folder in evidence.iterdir()
        if (folder / "records.json").is_file() and json.loads((folder / "quarantine.json").read_text())
    ]
    require(
        len(rejected) >= 2
        and all(len(json.loads((d / "records.json").read_text())) == 1 for d in rejected),
        "independent work not retained",
    )
    require(
        all((d / "provenance.json").stat().st_size > 2 for d in rejected), "missing field provenance"
    )
    return len(rejected)


def alternate(definition, profile, directory):
    other = deepcopy(definition)
    other.update(id="alternate_lab", profile="asset_read")
    other["operation"].update(path="/assets", records="inventory")
    for field in other["operation"]["fields"]:
        field["path"] = "details." + field["path"]
    for mapping in other["mappings"]:
        mapping["source"] = "details." + mapping["source"]
    other["identity"] = "details." + other["identity"]
    other["overrides"] = {"details." + k: v for k, v in other["overrides"].items()}
    enroll(
        other,
        profile
        | {"id": other["profile"], "path": "/assets", "management_sources": ["details.IPAddress"]},
    )
    target = directory / "alternate_lab.json"
    require(api_job.run(other["id"], target) == 0, "second source")
    return json.loads(target.read_text())


def integration():
    from lab.release_delivery import exercise

    with tempfile.TemporaryDirectory() as tmp, chdir(tmp), source() as (state, profile):
        shutil.copytree(ROOT / "examples", "examples")
        Path("automation").mkdir()
        definition = enroll(json.loads((EXPORT / (NAME + ".json")).read_text()), profile)
        require(api_job.preflight(NAME) == 0, "preflight")
        directory = Path(tmp) / "runner"
        directory.mkdir(mode=0o700)
        output = directory / (NAME + ".json")
        require(api_job.run(NAME, output) == 0, "initial snapshot")
        records = json.loads(output.read_text())
        require(
            len(records) == 2 and state["requests"] == ["/devices", "/devices?page=2"], "initial pages"
        )
        require(output.stat().st_mode & 0o777 == 0o600, "public snapshot")
        quarantines = drift(definition, state, output)
        second = alternate(definition, profile, directory)
        require(
            all(
                all(a[k] == b[k] for k in ("device", "endpoint", "vlan", "observation"))
                for a, b in zip(records, second, strict=True)
            ),
            "changed consumer semantics",
        )
        enroll(definition, profile)
        require(api_job.run(NAME, output) == 0, "paired rollback")
        require(
            definition["operation"]
            in api_schema.discover((ROOT / "examples/api/openapi.json").read_text(), False),
            "unexpected schema",
        )
        delivery = exercise(directory, definition, profile, records, second)
        tx = records[0]["transaction_id"]
        events = api_runtime.trace(directory, tx)
        stages = {event["stage"] for event in events}
        require(
            {
                "ingress",
                "authentication",
                "collection",
                "mapping",
                "normalization",
                "validation",
                "reconciliation",
                "output",
                "downstream_execution",
                "receipt",
                "failure_handling",
                "replay",
            }
            <= stages,
            "missing stages",
        )
        require(
            any(
                event.get("code") and event["outcome"] in ("failed", "uncertain", "rejected")
                for event in events
            ),
            "no failed stage",
        )
        require(
            all(
                event["transaction_id"] == tx and event.get("trace_id") and event.get("span_id")
                for event in events
            ),
            "missing correlation",
        )
        for path in [*directory.rglob("*"), EXPORT / "approved_lab.json", EXPORT / "proposal.yml"]:
            if path.is_file():
                data = path.read_bytes()
                require(
                    not any(
                        s in data
                        for s in (
                            os.environ["NETOPS_API_TOKEN"].encode(),
                            b"#session=",
                            b"UNSELECTED-MARKER",
                        )
                    ),
                    "retained marker",
                )
        publish(
            delivery
            | {
                "trace_stages": len(stages),
                "quarantines": quarantines,
                "source_swap": True,
                "version_refused": True,
                "count_drop": True,
                "definition_sha256": api_job.digest(definition),
                "leaks": 0,
            }
        )


if __name__ == "__main__":
    from lab.recovery_check import _empty_guest

    _empty_guest()
    {"browser": browser, "integration": integration}[sys.argv[1]]()
