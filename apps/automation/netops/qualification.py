"""Match exported facts to exact private hardware evidence. Never grant write access."""

import re
from datetime import UTC, datetime

from netops_inventory.model import Facts, label

from . import bootstrap, catalog, change, collectors


def _checks(platform):
    checks = ["facts", "archive"]
    if platform in collectors.SWITCH_PLATFORMS:
        checks.extend(["identity", "restore"])
    if platform in change.PORTS:
        checks.append("description")
    if platform in bootstrap.PROFILES:
        checks.append("notifications")
    return checks


def _key(row):
    return tuple(label(row[k]) for k in ("platform", "model", "release"))


def matrix(devices, facts, policy, library, *, now=None):
    now = now or datetime.now(UTC)
    if facts.keys() != {d.name for d in devices} or len({r["serial"] for r in facts.values()}) != len(
        devices
    ):
        raise ValueError("incomplete facts or duplicate serial")
    cohorts = {_key(row): [] for row in policy["cohorts"]}
    if len(cohorts) != len(policy["cohorts"]):
        raise ValueError("duplicate cohort")
    for d in devices:
        observed = Facts(**facts[d.name])
        if d.platform in {"aruba-ap", "aruba-wlc"}:
            raise ValueError("wireless systems need separate owner acceptance")
        catalog.definition(library, d, observed)
        key = (d.platform, d.model, observed.version)
        if key not in cohorts:
            raise ValueError(f"{d.name}: unreviewed firmware or hardware")
        cohorts[key].append(d.name)
    accepted = set()
    for row in policy["evidence"]:
        key = _key(row)
        check = row["check"]
        tested, expires = (datetime.fromisoformat(row[k]) for k in ("tested", "expires"))
        if (
            key not in cohorts
            or check not in _checks(key[0])
            or label(row["operator"]).casefold() == label(row["reviewer"]).casefold()
            or not re.fullmatch(r"[0-9a-f]{64}", row["evidence_sha256"])
            or not re.fullmatch(r"[0-9a-f]{40}", row["revision"])
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", row["ee"])
            or not tested <= now < expires
            or row["result"] != "pass"
            or (key, check) in accepted
        ):
            raise ValueError("invalid, expired or duplicate hardware evidence")
        if (row["revision"], row["ee"]) != (policy["revision"], policy["ee"]):
            raise ValueError("evidence is for another source or execution environment")
        accepted.add((key, check))
    return [
        {
            "platform": key[0],
            "model": key[1],
            "release": key[2],
            "devices": sorted(names),
            "pending": [op for op in _checks(key[0]) if (key, op) not in accepted],
        }
        for key, names in sorted(cohorts.items())
    ]
