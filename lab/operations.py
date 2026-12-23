"""Run a deterministic offline change rehearsal using only lab inventory and loopback SWIS."""

import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from connectors.solarwinds import connector as swis
from lab.monitoring import Monitoring
from lab.swis import simulator
from netops import change, collectors, maintenance, profiles, qualification, transition
from netops_inventory import source
from netops_inventory.model import inventory, load

EX = Path("examples")
NOW = datetime.fromisoformat("2026-01-01T12:45:00Z")


def setup():
    devices = inventory(EX / "inventory.yml")
    facts = load(EX / "facts.json")
    assets = {
        d.name: {
            "serial": facts[d.name]["serial"],
            "version": facts[d.name]["version"],
            "address": d.address,
            "node_id": d.source_id,
            "model": d.model,
            "active": True,
        }
        for d in devices
    }
    return devices, facts, Monitoring(assets)


def rehearse():
    devices, facts, monitoring = setup()
    library = Path("catalog")
    matrix = qualification.matrix(devices, facts, load(EX / "firmware.yml"), library)
    policy = load(EX / "service-paths.yml")
    sample = load(EX / "site-snapshot.yml")
    impact = maintenance.report(devices, policy, sample, "leaf-01", NOW)
    # Reconcile the stale camera before the separate retirement window.
    sample["nodes"][4]["seen"] = sample["captured"]
    retire = maintenance.report(devices, policy, sample, "edge-02", NOW)
    previews = []
    seen = set()
    for d in devices:
        if d.platform in seen or d.platform not in collectors.SWITCH_PLATFORMS:
            continue
        seen.add(d.platform)
        request = {
            "asset": d.name,
            "serial": facts[d.name]["serial"],
            "version": facts[d.name]["version"],
            "location": {"before": "staging", "after": "lab"},
        }
        previews.append(profiles.preview(d, facts[d.name], request))
    with simulator(monitoring=monitoring) as (_, env), patch.dict(os.environ, env):
        rows = swis.approved_nodes(devices)
        if source.proposal(devices, rows) != source.proposal(
            devices, load(EX.parent / "connectors/solarwinds/sample.json")
        ):
            raise ValueError("mock Orion identity mismatch")
        api = swis.Client()

        def snapshot():
            return api.post("Lab/Snapshot", {})

        def apply(analysis, **request):
            proposal = transition.plan(snapshot(), request, analysis, devices, library)
            body = {"plan": proposal, "approval": change.digest(proposal)}
            api.post("Lab/Commit", body)
            if api.post("Lab/Commit", body)["status"] != "replayed":
                raise RuntimeError("unsafe retry")

        apply(impact, action="dependencies", ticket="CHG-5001")
        alerts = api.post("Lab/Alerts", {"down": ["leaf-01", "access-01", "access-02", "edge-01"]})
        apply(
            impact,
            action="replace",
            ticket="CHG-5002",
            asset="leaf-01",
            serial="LAB1004",
            replacement="LAB2004",
            version="4.32.2F",
            reviewed_impact=change.digest(impact),
            backup_revision="a" * 40,
        )
        apply(
            retire,
            action="retire",
            ticket="CHG-5003",
            asset="edge-02",
            serial="LAB1003",
            reviewed_impact=change.digest(retire),
            backup_revision="b" * 40,
        )
        final = snapshot()
    return {
        "simulation_only": True,
        "hardware": matrix,
        "profiles": previews,
        "impact": impact,
        "alerts": alerts,
        "replacement": final["assets"]["leaf-01"],
        "retired": final["assets"]["edge-02"],
        "history": final["history"],
    }


if __name__ == "__main__":
    print(json.dumps(rehearse(), indent=2, sort_keys=True))
