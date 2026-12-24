"""The encrypted configuration archive (vendor API backups, Oxidized hook) and NetBox sync of firewalls."""

import json
from dataclasses import asdict
from pathlib import Path

from connectors.cloudvision import connector as cloudvision
from connectors.ion import connector as ion
from netops_inventory import onboard, source

from .. import Refused, backup, change, collectors, netbox, oxidized
from ..catalog import definition
from . import emit, reviewed

NAMES = (
    "backup",
    "sync",
    "oxidized-targets",
    "cloudvision-config",
    "archive-store",
    "backup-api",
    "ion-status",
)


def register(job):
    job("backup", target=True)
    job("backup-api")
    job("ion-status", target=True)
    job("oxidized-targets").add_argument(
        "--settings", type=Path, default=Path("inventory/onboarding.yml")
    )
    job("cloudvision-config", target=True)
    job("archive-store", target=True).add_argument("file", type=Path)
    job("sync", target=True, write=True)


def run(args, devices, device):
    match args.cmd:
        case "ion-status":
            if device.platform != "ion":
                raise ValueError("ion-status is for ION routers")
            emit(ion.status(device))
        case "backup-api":
            # Everything Oxidized does not fetch. One failure must not cost the others their backup.
            result = {}
            for each in devices:
                if each.platform in ("panos", "ion"):
                    try:
                        facts, config = collectors.collect(each, backup=True)
                        result[each.name] = backup.save(each, config, facts=facts)
                    except Exception as error:
                        result[each.name] = (
                            f"failed: {str(error) if isinstance(error, ValueError) else type(error).__name__}"
                        )
            emit(result)
            return 2 if any(value.startswith("failed") for value in result.values()) else 0
        case "oxidized-targets":
            print(oxidized.targets(devices, onboard.read_from_cloudvision(args.settings)), end="")
        case "cloudvision-config":
            if device.platform != "eos":
                raise Refused("CloudVision manages Arista switches only")
            try:
                known, config = cloudvision.configuration(device.name, cloudvision.load_mapping())
            except (ValueError, RuntimeError) as error:  # our own words, without device output
                raise Refused(str(error)) from None
            facts = {key: known[key] for key in ("model", "serial", "version")}
            print(oxidized.CLOUDVISION + json.dumps(facts))
            print(config, end="")
        case "archive-store":
            emit({"snapshot": oxidized.store(device, args.file, args.library)})
        case "backup" | "sync":
            facts, config = collectors.collect(device, backup=args.cmd == "backup")
            row = definition(args.library, device, facts)
            if args.cmd == "backup":
                emit({"snapshot": backup.save(device, config, facts=facts)})
                return 0
            records = [(device, facts, row)]
            plan = {
                "device": asdict(device),
                "facts": asdict(facts),
                "definition": change.digest(row),
                "url": source.endpoint("NETBOX_URL"),
                "actions": netbox.sync(records),
            }
            if reviewed(args, plan):
                actions = netbox.sync(records, apply=True, expected=plan["actions"])
                emit({"writes": len(actions)})
    return 0
