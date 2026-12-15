"""Compare sanitized AWX inventory to explicit owner mappings. No network or write mode."""

import argparse
import json
from pathlib import Path

from netops_inventory.model import load

ROOT = Path(__file__).resolve().parents[2]


def plan(catalog, existing, mapping):
    jobs = catalog["jobs"]
    if set(mapping) - jobs.keys():
        raise ValueError("unknown capability in mapping")
    if isinstance(existing, dict):
        if existing.get("next") or existing.get("count") != len(existing["results"]):
            raise ValueError("incomplete AWX export; combine every page first")
        existing = existing["results"]
    templates = {}
    for job in existing:
        key = job["id"]
        if type(key) is not int or key <= 0 or key in templates:
            raise ValueError("expected distinct positive AWX job template IDs")
        templates[key] = job["name"]
    decisions = []
    mapped = set()
    for name, policy in jobs.items():
        ids = mapping.get(name)
        if ids is not None and (
            not isinstance(ids, list)
            or any(type(i) is not int or i not in templates for i in ids)
            or len(ids) != len(set(ids))
        ):
            raise ValueError(f"{name}: expected distinct existing job template IDs")
        disposition = "review" if ids is None else "reuse" if ids else "gap"
        if ids and policy["access"] == "write" and len(ids) > 1:
            disposition = "review ownership"
        mapped.update(ids or [])
        decisions.append(
            {
                "operation": name,
                "access": policy["access"],
                "decision": disposition,
                "templates": [{"id": i, "name": templates[i]} for i in ids or []],
            }
        )
    return {
        "capabilities": decisions,
        "preserve_unmapped_ids": sorted(templates.keys() - mapped),
        "review_netbox_ownership": bool(mapping.get("sync") and mapping.get("diode")),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("templates", type=Path)
    parser.add_argument("mapping", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            plan(
                load(ROOT / "automation/catalog.yml"),
                json.loads(args.templates.read_text(encoding="utf-8")),
                load(args.mapping),
            ),
            indent=2,
        )
    )
