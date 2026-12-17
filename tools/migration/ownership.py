"""Check a sanitized AWX ownership export. No controller connection or template mutations."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from netops_inventory.model import identifier, label, load

from .plan import ROOT, plan


def assess(catalog, existing, mapping, export):
    reuse = plan(catalog, existing, mapping)
    if export["complete"] is not True or export["count"] != len(export["routes"]):
        raise ValueError("incomplete workflow and schedule export")
    owned = defaultdict(set)
    issues = []
    routes = set()
    mapped = set()
    for row in export["routes"]:
        operation, job = row["operation"], row["template"]
        route = label(row["route"])
        if route in routes or type(job) is not int or job not in mapping.get(operation, []):
            raise ValueError("duplicate route or unmapped job template")
        routes.add(route)
        mapped.add((operation, job))
        access = catalog["jobs"][operation]["access"]
        if access not in ("write", "archive") or type(row["enabled"]) is not bool:
            raise ValueError("provide explicit writer routes only")
        if not row["enabled"]:
            continue
        site = identifier(row["site"])
        if access == "write" and row["approval_before_write"] is not True:
            issues.append({"route": route, "reason": "no upstream approval"})
        if not row["resources"] or not isinstance(row["resources"], list):
            raise ValueError("declare concrete field ownership")
        for field in row["resources"]:
            owned[site, identifier(field)].add(route)
    for (site, field), writers in sorted(owned.items()):
        if len(writers) > 1:
            issues.append({"site": site, "resource": field, "writers": sorted(writers)})
    for operation, jobs in mapping.items():
        if catalog["jobs"][operation]["access"] in ("write", "archive"):
            for job in jobs:
                if (operation, job) not in mapped:
                    issues.append({"template": job, "reason": "missing route disposition"})
    if reuse["preserve_unmapped_ids"]:
        issues.append({"unclassified_templates": reuse["preserve_unmapped_ids"]})
    return {"blocked": bool(issues), "issues": issues, "routes": sorted(routes)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("templates", "mapping", "routes"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    result = assess(
        load(ROOT / "automation/catalog.yml"),
        load(args.templates),
        load(args.mapping),
        load(args.routes),
    )
    print(json.dumps(result, indent=2))
    raise SystemExit(2 if result["blocked"] else 0)
