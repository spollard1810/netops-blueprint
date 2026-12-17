"""Generate native AWX KV-v2 input-source declarations. Never accept credential values."""

import argparse
import json
from pathlib import Path

from netops_inventory.model import identifier, load
from netops_inventory.setup import credential_types

ROLES = {
    "solarwinds-read": ("SolarWinds", {"solarwinds", "intake"}),
    "switch-read": ("Switch", {"facts", "backup", "sync", "diode"}),
    "switch-write": ("Switch", {"description", "identity", "bootstrap"}),
}


def compile_links(policy, mapping):
    if set(policy) != {"organization", "mount", "scope", "credentials"}:
        raise ValueError("expected references only")
    mount, scope = identifier(policy["mount"]), identifier(policy["scope"])
    org = policy["organization"]
    if type(org) is not int or org <= 0 or not policy["credentials"]:
        raise ValueError("pin an organization and at least one credential")
    types = {row["name"]: row for row in credential_types()}
    ids, jobs = set(), set()
    result = []
    for role, entry in policy["credentials"].items():
        if role not in ROLES or set(entry) != {"source", "target", "templates"}:
            raise ValueError("invalid credential role or extra data")
        kind, allowed = ROLES[role]
        for key in ("source", "target"):
            number = entry[key]
            if type(number) is not int or number <= 0 or number in ids:
                raise ValueError("require separate credential IDs for each role")
            ids.add(number)
        templates = entry["templates"]
        if not isinstance(templates, list) or not templates:
            raise ValueError("explicit template IDs required")
        for job in templates:
            operations = {op for op, targets in mapping.items() if job in targets}
            if (
                type(job) is not int
                or job <= 0
                or job in jobs
                or not operations
                or not operations <= allowed
            ):
                raise ValueError("template must have a single privilege class")
            jobs.add(job)
        kind = "NetOps | " + kind
        fields = [f["id"] for f in types[kind]["inputs"]["fields"] if f.get("secret")]
        for field in fields:
            result.append(
                {
                    "role": role,
                    "organization": org,
                    "type": kind,
                    "templates": templates,
                    "source_credential": entry["source"],
                    "target_credential": entry["target"],
                    "input_field_name": field,
                    "metadata": {
                        "secret_backend": mount,
                        "secret_path": f"{scope}/{role}",
                        "secret_key": field,
                    },
                }
            )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy", type=Path)
    parser.add_argument("mapping", type=Path)
    args = parser.parse_args()
    print(json.dumps(compile_links(load(args.policy), load(args.mapping)), indent=2))
