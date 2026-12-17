"""One snapshot per approved source. NetBox Data Files are not operational devices."""

import json
import os
import time
from datetime import UTC, datetime

import requests
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from netops import feeds
from netops_inventory.model import identifier, load

from .identity import STATE, credentials, save

PUBLISHED = STATE / "published"
PLATFORM = STATE / "platform.json"


def configuration(path=PLATFORM):
    cfg = load(path)
    if "profiles" in cfg:
        from .environment import validate

        validate(cfg)
    elif cfg.keys() != {"sources", "hostname", "controllers", "interval_minutes", "certificate_days"}:
        raise ValueError("unexpected platform settings")
    if type(cfg["controllers"]) is not bool:
        raise ValueError("invalid platform configuration")
    if type(cfg["interval_minutes"]) is not int or not 1 <= cfg["interval_minutes"] <= 1440:
        raise ValueError("interval must be 1..1440 minutes")
    if not isinstance(cfg["sources"], dict):
        raise ValueError("expected named sources")
    for name, source in cfg["sources"].items():
        identifier(name)
        feeds.validate(source)
    return cfg


def install_config(path):
    cfg = configuration(path)
    previous = configuration()
    for key in ("controllers", "hostname", "certificate_days"):
        if previous[key] != cfg[key]:
            raise ValueError("runtime configure accepts sources and interval only")
    for name, source in cfg["sources"].items():
        original = previous["sources"].get(name)
        if original and {k: v for k, v in original.items() if k != "enabled"} != {
            k: v for k, v in source.items() if k != "enabled"
        }:
            raise ValueError("use a new source name for changed origin, trust or scope")
    if previous["sources"].keys() - cfg["sources"].keys():
        raise ValueError("disable retired sources instead of reusing names")
    binding = STATE / "poller.json"
    if binding.exists():
        owner = json.loads(binding.read_text()).get("source")
        if owner and (
            previous["sources"][owner] != cfg["sources"][owner]
            or previous["interval_minutes"] != cfg["interval_minutes"]
        ):
            raise ValueError(
                "pause and review the AWX schedule separately; do not change its source or interval here"
            )
    if "profiles" in previous and "profiles" not in cfg:
        raise ValueError("keep the complete private environment file")
    if "profiles" in cfg:
        from .environment import disable, grant

        for name, rule in cfg["profiles"].items():
            if rule["enabled"]:
                grant(name)
            elif previous.get("profiles", {}).get(name, {}).get("enabled"):
                disable(name)
    save(PLATFORM, cfg)


def publish():
    binding = json.loads((STATE / "netbox-reader.json").read_text())
    url = f"http://127.0.0.1:8081/api/core/data-sources/{binding['id']}/"
    with requests.Session() as client:
        client.trust_env = False
        client.headers["Authorization"] = binding["auth"]

        def api(method):
            response = client.request(
                method, url + ("sync/" if method == "POST" else ""), timeout=15, allow_redirects=False
            )
            if response.status_code != 200:
                raise RuntimeError(f"NetBox sync HTTP {response.status_code}")
            return response.json()

        before = api("GET")
        if (
            before["source_url"] != "file:///srv/observations"
            or before["type"]["value"] != "local"
            or not before["enabled"]
        ):
            raise ValueError("NetBox data source changed")
        api("POST")
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            current = api("GET")
            status = current["status"]["value"]
            if status == "completed" and current["last_synced"] != before["last_synced"]:
                print("NetBox data files:", current["file_count"])
                return
            if status == "failed":
                raise RuntimeError("NetBox data source job failed")
            time.sleep(1)
        raise TimeoutError("NetBox worker did not confirm sync")


def update(name, source):
    rows = feeds.fetch(name, source, credentials(name))
    if not rows:
        raise ValueError("empty source; previous inventory retained")
    path = PUBLISHED / (name + ".json")
    if path.exists():
        old = json.loads(path.read_text())
        if len(rows) < len(old["records"]):
            raise ValueError("inventory shrank; independent reconciliation required")
    return {"kind": source["kind"], "site": source.get("site"), "records": rows}


def write_snapshot(name, doc):
    # NetBox containers have group 0. Never mount the credentials directory into the worker.
    path = PUBLISHED / (name + ".json")
    temporary = PUBLISHED / ("." + name + ".json")
    save(temporary, doc)
    os.chmod(temporary, 0o640)
    temporary.replace(path)


def run(cfg):
    import fcntl

    with (STATE / "sync.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        errors = []
        binding = STATE / "poller.json"
        owner = json.loads(binding.read_text()).get("source") if binding.exists() else None
        attempted = False
        for name, source in cfg["sources"].items():
            if not source.get("enabled") or name == owner:
                continue
            attempted = True
            stamp = datetime.now(UTC).isoformat()
            last = STATE / "results" / (name + ".json")
            try:
                inventory = update(name, source)
                write_snapshot(name, {**inventory, "checked": stamp})
            except (
                OSError,
                requests.RequestException,
                RuntimeError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
                ElementTree.ParseError,
                DefusedXmlException,
            ) as exc:
                errors.append(name)
                save(last, {"state": "held", "attempt": stamp, "error": type(exc).__name__})
                print(name, "held; last complete snapshot retained:", type(exc).__name__)
                continue
            save(last, {"state": "collected", "attempt": stamp, "count": len(inventory["records"])})
            print(name, len(inventory["records"]), "records")
        if attempted:
            publish()
            save(STATE / "last-publication", datetime.now(UTC).isoformat())
        if errors:
            raise RuntimeError("held sources: " + ", ".join(errors))
