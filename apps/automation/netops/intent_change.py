"""One separately privileged, explicitly enabled operation: one endpoint description."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from netops_inventory.model import load

from . import assessment, change, intent, intent_netbox, maintenance, qualification
from .intent_parse import project


def propose(device, spec, request, report, raw, impact, firmware, now):
    pin = spec["pin"]
    if (
        set(request)
        != {
            "ticket",
            "asset",
            "interface",
            "opens",
            "closes",
            "observed",
            "intent",
            "impact",
            "reviewer",
            "requester",
        }
        or request["asset"] != device.name
        or pin["stage"] not in {"change_eligible", "managed"}
    ):
        raise ValueError("ineligible change")
    intent.ticket(request["ticket"])
    if (
        not request["reviewer"].strip()
        or not request["requester"].strip()
        or request["reviewer"].strip().casefold() == request["requester"].strip().casefold()
    ):
        raise ValueError("independent review required")
    if not assessment.instant(request["opens"]) <= now < assessment.instant(request["closes"]):
        raise ValueError("outside maintenance window")
    if (
        (request["intent"], request["observed"], request["impact"])
        != (spec["revision"], report["observed"], change.digest(impact))
        or impact["target"] != device.name
        or impact["site"] != device.site
        or device.name in impact["attention"]
    ):
        raise ValueError("review fresh scope and impact")
    port = request["interface"]
    key = "description:" + port
    result = report["resources"].get(key, {})
    if (
        port in spec["protected"]
        or device.platform not in change.PORTS
        or not re.fullmatch(change.PORTS[device.platform], port)
        or result.get("mode") != "approval_required"
        or result.get("owner") != "network"
        or result.get("state") not in {"drift", "pending"}
        or result.get("decision", "request_change") != "request_change"
        or report["status"] in {"unknown", "conflict", "expired", "stale", "baseline_review"}
    ):
        raise ValueError("protected, conflicting or unapproved domain")
    if assessment.instant(report["valid_until"]) <= now:
        raise ValueError("stale evidence")
    before = project(spec, raw)[key]
    after = spec["values"]["interfaces"][port]["description"]
    if not before or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,62}", before) or before == after:
        raise ValueError("require a safe reversible description")
    return {
        "target": spec["target"],
        "review": request,
        "firmware": pin["firmware"],
        "qualification": change.digest(firmware),
        "config_sha256": sha256(raw).hexdigest(),
        "change": {
            "ticket": request["ticket"],
            "device": device.name,
            "serial": pin["serial"],
            "interface": port,
            "before": before,
            "after": after,
        },
    }


def run(api, devices, device, spec, request, approval, library, raw=None, verify=False):
    now = datetime.now(UTC)
    row = intent_netbox.verify(api, spec)
    if row["status"]["value"] != "active" or "intent-change-approved" not in {
        tag["slug"] for tag in row["tags"]
    }:
        raise ValueError("active reviewed canary required")
    scope = Path("inventory")
    observations = Path("/runner/observations")
    facts = load(observations / "facts.json")
    firmware = load(scope / "firmware.yml")
    cohorts = qualification.matrix(devices, facts, firmware, library, now=now)
    cohort = next(item for item in cohorts if device.name in item["devices"])
    if (
        cohort["pending"]
        or facts[device.name]["serial"] != spec["pin"]["serial"]
        or cohort["release"] != spec["pin"]["firmware"]
    ):
        raise ValueError("hardware not qualified")
    impact = maintenance.report(
        devices,
        load(scope / "paths" / f"{device.site}.yml"),
        load(observations / f"{device.site}.json"),
        device.name,
        now,
    )
    rev = request["observed"]
    snapshots = assessment.evidence(device, spec, rev)
    report = assessment.compare(spec, rev, snapshots, now)
    document = propose(device, spec, request, report, snapshots[rev][1], impact, firmware, now)
    one = None if raw is None else raw[device.name]
    if approval is None:
        if verify:
            raise ValueError("verification needs the approved plan")
        found = change.description(device, document, one)
        return found if one is None else found | {"inverse": document["change"]["before"]}
    if spec["pin"]["stage"] != "managed":
        raise ValueError("plan only")
    change.authorize(document, approval)
    # The protected writer template supplies the identity lock independently of the Git policy.
    import os

    if (
        os.environ.get("INTENT_CANARY") != device.name
        or os.environ.get("INTENT_REVISION") != firmware["revision"]
        or os.environ.get("INTENT_EE") != firmware["ee"]
        or os.environ.get("INTENT_WRITER_LEASE") != request["ticket"]
    ):
        raise ValueError("deployment disabled")

    def recheck(facts, config):
        from .catalog import definition

        definition(library, device, facts)
        if (facts.serial, facts.version) != (spec["pin"]["serial"], spec["pin"]["firmware"]) or sha256(
            config
        ).hexdigest() != document["config_sha256"]:
            raise ValueError("changed since review")
        if intent_netbox.verify(api, spec)["last_updated"] != row["last_updated"] or datetime.now(
            UTC
        ) >= min(
            assessment.instant(request["closes"]),
            assessment.instant(report["valid_until"]),
            assessment.instant(impact["as_of"]) + timedelta(minutes=15),
        ):
            raise ValueError("admission or window changed")

    return change.description(device, document, one, approval, verify=verify, recheck=recheck)
