"""Archive-only evidence. Report status and references, not configuration or secrets."""

import json
import os
import subprocess
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree.ElementTree import ParseError

import pyrage
from defusedxml.common import DefusedXmlException
from hier_config.exceptions import DuplicateChildError

from netops_inventory.model import label

from . import change, config_diff, intent
from .intent_parse import project, resources

VERSION = "2:hier-config-3.7.1"
ORDER = (
    "unknown",
    "stale",
    "unsupported",
    "conflict",
    "expired",
    "drift",
    "baseline_review",
    "review",
    "pending",
    "verify",
    "exception",
    "compliant",
    "unmanaged",
)
EVIDENCE_ERRORS = (
    ValueError,
    KeyError,
    TypeError,
    UnicodeError,
    IndexError,
    ParseError,
    DefusedXmlException,
    DuplicateChildError,
    subprocess.SubprocessError,
    OSError,
    pyrage.DecryptError,
)


def instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("UTC offset required")
    return result.astimezone(UTC)


def normalize(key, value):
    if key in {"ntp", "logging", "vlans"} and isinstance(value, list):
        return sorted(value)
    return value


def classify(key, mode, want, old, actual, approved):
    # A snapshot alone never constitutes baseline authorization.
    if not approved:
        return "baseline_review"
    a, b, c = [normalize(key, v) for v in (want, old, actual)]
    if mode == "required" and isinstance(a, list):
        if set(a) <= set(c):
            return "compliant" if set(a) <= set(b) else "verify"
        # Required membership is unordered even for otherwise ordered resources (DNS).
        a = sorted(set(a))
        b, c = sorted(set(a) & set(b)), sorted(set(a) & set(c))
    if a == b == c:
        return "compliant"
    if b == c:
        return "pending"
    if a == c:
        return "verify"
    return "drift" if a == b else "conflict"


def reviews(pin, wanted, now):
    decisions = {}
    deadlines = []
    for group in ("exceptions", "decisions"):
        for rule in pin.get(group, []):
            fields = {"resource", "serial", "approved_by", "reason", "ticket", "expires"}
            fields.add("permitted" if group == "exceptions" else "action")
            key = rule["resource"]
            if (
                set(rule) != fields
                or key not in wanted
                or key in decisions
                or rule["serial"] != pin["serial"]
            ):
                raise ValueError("invalid or overlapping review scope")
            if group == "decisions" and rule["action"] not in {
                "adopt",
                "request_change",
                "defer",
                "investigate",
                "unmanage",
            }:
                raise ValueError("invalid review decision")
            label(rule["approved_by"])
            label(rule["reason"], 512)
            intent.ticket(rule["ticket"])
            deadline = instant(rule["expires"])
            if deadline > now:
                deadlines.append(deadline)
            decisions[key] = rule
    return decisions, deadlines


def report(spec, observed, captured=None, status="unknown"):
    return {
        "device": spec["target"]["name"],
        "site": spec["target"]["site"],
        "stage": spec["pin"]["stage"],
        "revision": spec["revision"],
        "observed": observed,
        "baseline": spec["pin"].get("baseline", {}).get("revision"),
        "captured": captured,
        "valid_until": None,
        "status": status,
        "resources": {},
        "protected": spec["protected"],
    }


def compare(spec, observed, snapshots, now, cache=None):
    pin = spec["pin"]
    baseline = pin.get("baseline", {}).get("revision")
    receipt, raw = snapshots[observed]
    captured = instant(receipt["captured"])
    out = report(spec, observed, captured.isoformat())
    for rev in {observed, baseline} - {None}:
        meta, data = snapshots[rev]
        if (
            meta["serial"] != pin["serial"]
            or meta["firmware"] != pin["firmware"]
            or instant(meta["captured"]) > captured
            or sha256(data).hexdigest() != meta["digest"]
        ):
            return out
    if captured > now:
        return out
    deadline = captured + timedelta(minutes=spec["max_age_minutes"])
    if deadline <= now:
        return out | {"status": "stale", "valid_until": deadline.isoformat()}
    wanted = resources(spec["values"])
    decisions, deadlines = reviews(pin, wanted, now)
    out["valid_until"] = min([deadline, *deadlines]).isoformat()
    fingerprint = change.digest(
        [
            VERSION,
            spec["revision"],
            receipt["digest"],
            baseline,
            [name for name, d in decisions.items() if instant(d["expires"]) <= now],
        ]
    )
    if cache and cache.is_symlink():
        raise ValueError("unsafe cache location")
    if cache and cache.exists():
        saved = json.loads(cache.read_text())
        if saved["key"] == fingerprint:
            return out | {"status": saved["status"], "resources": saved["resources"]}
    deployed = project(spec, raw)
    previous = project(spec, snapshots[baseline][1]) if baseline else {}
    for resource, desired in wanted.items():
        domain = resource.split(":")[0]
        rule = spec["rules"][domain]
        actual = deployed[resource]
        state = classify(
            resource, rule["mode"], desired, previous.get(resource), actual, bool(baseline)
        )
        if actual is None and domain == "lldp":
            state = "unknown"
        item = {"state": state, **rule}
        if resource in decisions:
            decision = decisions[resource]
            item["ticket"] = decision["ticket"]
            if instant(decision["expires"]) <= now:
                item["state"] = "expired"
            elif (
                "permitted" in decision
                and state not in ("compliant", "unknown", "baseline_review")
                and normalize(resource, actual) == normalize(resource, decision["permitted"])
            ):
                item["state"] = "exception"
            elif "action" in decision:
                item["decision"] = decision["action"]
                if decision["action"] == "unmanage":
                    item["state"] = "unmanaged"
        out["resources"][resource] = item
    for key in spec["unsupported"]:
        if key in spec["rules"]:
            out["resources"][key] = {"state": "unsupported", **spec["rules"][key]}
        else:
            out["resources"][key] = {
                "state": "unsupported",
                "mode": "protected",
                "owner": "network",
                "severity": "high",
            }
    for key, rule in spec["rules"].items():
        if rule["mode"] in {"unmanaged", "protected"}:
            out["resources"][key] = {"state": rule["mode"], **rule}
    states = {item["state"] for item in out["resources"].values()}
    out["status"] = next(s for s in ORDER if s in states)
    if cache:
        with NamedTemporaryFile("w", dir=cache.parent, delete=False) as stream:
            json.dump(
                {"key": fingerprint, "resources": out["resources"], "status": out["status"]}, stream
            )
        os.replace(stream.name, cache)
    return out


def evidence(device, spec, observed):
    refs = [intent.revision(observed)]
    if baseline := spec["pin"].get("baseline"):
        refs.append(baseline["revision"])
    return config_diff._snapshots(device, *refs, evidence=True)


def evaluate(device, spec, observed, *, now=None, cache=None):
    intent.revision(observed)
    try:
        snapshots = evidence(device, spec, observed)
        return compare(spec, observed, snapshots, now or datetime.now(UTC), cache)
    except EVIDENCE_ERRORS:
        return report(spec, observed)


def candidate(spec, raw):
    data = project(spec, raw)
    proposal = {}
    for name, value in data.items():
        if value is None or value == []:
            continue
        if ":" in name:
            domain, port = name.split(":")
            port_data = proposal.setdefault("interfaces", {}).setdefault(
                port, {"profile": spec["values"]["interfaces"][port]["profile"]}
            )
            port_data[domain] = value
        else:
            proposal[name] = value
    if proposal:
        intent.validator(Path("intent")).validate(proposal)
    return proposal


def summarize(rows):
    sites = defaultdict(Counter)
    for row in rows:
        sites[row["site"]][row["status"]] += 1
    return {site: dict(counts) for site, counts in sites.items()}
