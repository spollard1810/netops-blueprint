"""Compare redacted cutover evidence. Never controls services, DNS or credentials."""

import argparse
import json
import re
from pathlib import Path

from netops_inventory.model import load

STATE = {
    "netbox": ("devices", "permissions", "fields", "media", "plugins", "key_references"),
    "netdisco": ("devices", "history", "configuration"),
    "gitea": ("refs", "repositories", "lfs", "permissions", "key_references"),
    "awx": (
        "templates",
        "workflows",
        "inventories",
        "schedules",
        "credentials",
        "permissions",
        "ee_digests",
        "key_references",
    ),
    "updater": ("inventory", "mappings"),
    "vault": ("policies", "mounts", "recovery_references"),
    "postgres": ("roles", "extensions", "grants"),
}
CHECKS = {
    "local_login",
    "denied_access",
    "vault_lookups",
    "mtls",
    "restore",
    "job_drain",
    "rollback",
    "identity_match",
    "writer_ownership",
}


def assess(manifest):
    if not re.fullmatch(r"CHG-[0-9]+", manifest["ticket"]):
        raise ValueError("pin a change ticket")
    holds = []
    if manifest["mode"] not in {"rehearsal", "cutover", "rollback"}:
        raise ValueError("invalid mode")
    if manifest["mode"] == "rehearsal" and manifest["isolated"] is not True:
        holds.append("isolate rehearsal")
    if manifest["mode"] != "rehearsal" and manifest["old_writers_stopped"] is not True:
        holds.append("fence old writers")
    if manifest["new_writers_stopped"] is not True:
        holds.append("fence new writers")
    if manifest["mode"] == "rollback" and manifest["new_writes"] is not False:
        holds.append("reconcile post-cutover writes before rollback")
    if not re.fullmatch(r"[a-f0-9]{64}", manifest["backup_manifest_sha256"]):
        holds.append("missing backup manifest")
    for name in sorted(CHECKS):
        if manifest["checks"].get(name) is not True:
            holds.append(name)
    if (manifest["source"].keys() | manifest["candidate"].keys()) - STATE.keys():
        holds.append("unmapped service")
    for product, fields in STATE.items():
        old = manifest["source"].get(product, {})
        new = manifest["candidate"].get(product, {})
        if not old.get("version") or old["version"] != new.get("version"):
            holds.append(f"{product}: version")
        for field in (*fields, "local_accounts"):
            value = old.get(field, "")
            if (
                not isinstance(value, str)
                or not re.fullmatch("[a-f0-9]{64}", value)
                or value != new.get(field)
            ):
                holds.append(f"{product}: {field}")
    return {
        "ticket": manifest["ticket"],
        "mode": manifest["mode"],
        "blocked": bool(holds),
        "holds": holds,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, nargs="?")
    parser.add_argument("--template", action="store_true")
    args = parser.parse_args()
    if args.template:
        state = {
            name: dict.fromkeys(("version", *fields, "local_accounts"), "")
            for name, fields in STATE.items()
        }
        print(
            json.dumps(
                {
                    "ticket": "",
                    "mode": "rehearsal",
                    "isolated": False,
                    "old_writers_stopped": False,
                    "new_writers_stopped": False,
                    "new_writes": None,
                    "backup_manifest_sha256": "",
                    "checks": dict.fromkeys(sorted(CHECKS), False),
                    "source": state,
                    "candidate": state,
                },
                indent=2,
            )
        )
        raise SystemExit(0)
    if not args.manifest:
        parser.error("pass a manifest or --template")
    report = assess(load(args.manifest))
    print(json.dumps(report, indent=2))
    raise SystemExit(2 if report["blocked"] else 0)
