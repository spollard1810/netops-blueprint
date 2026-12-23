"""Compile offline, site-limited Orion import waves. No admission or deployment."""

import argparse
import json
import os
from itertools import batched
from pathlib import Path

from automation.reconcile import validate
from connectors.solarwinds.intake import assess
from netops_inventory.model import identifier, inventory, label, load


def waves(scope, devices, export):
    if set(scope) != {"site", "source", "models", "roles", "wave_size"}:
        raise ValueError("expected site, source, roles, models and wave_size")
    site = identifier(scope["site"])
    source = identifier(scope["source"])
    limit = scope["wave_size"]
    if (
        type(limit) is not int
        or not 1 <= limit <= 100
        or not isinstance(scope["roles"], list)
        or not scope["roles"]
        or not scope["models"]
    ):
        raise ValueError("invalid site scope")
    roles = {identifier(name) for name in scope["roles"]}
    by_id = {
        d.source_id: d
        for d in devices
        if d.site == site and d.role in roles and d.model in scope["models"]
    }
    if not by_id:
        raise ValueError("no approved targets")
    seen = assess(export, devices)
    candidates = {r["node_id"]: r for r in seen["candidates"]}
    approved = []
    for node_id in sorted(by_id, key=int):
        device = by_id[node_id]
        mapping = scope["models"][device.model]
        row = candidates.get(node_id)
        if (
            not row
            or set(mapping) != {"machine_type", "device_type"}
            or row["review"] != "known-mapping"
            or row["caption"] != device.name
            or row["machine_type"] != label(mapping["machine_type"])
        ):
            raise ValueError("missing or conflicting source identity; no proposal")
        approved.append(
            {
                "node_id": int(node_id),
                "site": site,
                "role": device.role,
                "address": device.address,
                "name": device.name,
                "machine_type": row["machine_type"],
                "device_type": identifier(mapping["device_type"]),
            }
        )
    result = []
    for batch in batched(approved, limit):
        proposal = {"source": source, "mode": "plan", "import": list(batch), "enroll": []}
        validate(proposal)
        result.append(proposal)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("scope", "inventory", "export", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args(argv)
    docs = waves(load(args.scope), inventory(args.inventory), load(args.export))
    os.umask(0o077)
    args.output.mkdir(mode=0o700)
    for n, doc in enumerate(docs, 1):
        (args.output / f"plan-{n:04}.json").write_text(json.dumps(doc, indent=2) + "\n")
    print("Private plan waves:", len(docs), "· no writers or schedules changed")


if __name__ == "__main__":
    main()
