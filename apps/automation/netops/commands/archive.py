"""Facts, the encrypted configuration archive (backup, Oxidized hook, diff, compliance) and NetBox device sync."""

from dataclasses import asdict
from pathlib import Path

from netops_inventory import source
from netops_inventory.model import load

from .. import backup, change, collectors, config_diff, diode, netbox, oxidized
from ..catalog import definition
from . import emit, reviewed

NAMES = ("config-diff", "compliance", "collect", "backup", "sync", "oxidized-targets", "archive-store")


def register(job):
    cmd = job("config-diff", target=True)
    cmd.add_argument("before")
    cmd.add_argument("after")
    cmd.add_argument("--output", type=Path)
    cmd = job("compliance", target=True)
    cmd.add_argument("policy", type=Path)
    cmd.add_argument("observed")
    job("collect", target=True)
    job("backup", target=True)
    job("oxidized-targets")
    job("archive-store", target=True).add_argument("file", type=Path)
    cmd = job("sync", target=True, write=True)
    cmd.add_argument("--sink", choices=["netbox", "diode"], default="netbox")
    # netdisco: SNMP facts. archive: the identity Oxidized proved at its last fetch (switches whose SNMP does not
    # report a software version, such as vEOS).
    cmd.add_argument("--facts", choices=["netdisco", "archive"], default="netdisco")


def run(args, devices, device):
    match args.cmd:
        case "config-diff":
            emit(config_diff.compare(device, args.before, args.after, args.output))
        case "compliance":
            result = config_diff.compliance(device, load(args.policy), args.observed)
            emit(result)
            if result["status"] == "drift":
                return 2
        case "oxidized-targets":
            print(oxidized.targets(devices), end="")
        case "archive-store":
            emit({"snapshot": oxidized.store(device, args.file, args.library)})
        case "collect" | "backup" | "sync":
            if args.cmd == "sync" and args.facts == "archive":
                if not collectors.switch(device):
                    raise ValueError("archive facts exist for switches only")
                facts, config = config_diff.latest_facts(device), None
            else:
                facts, config = collectors.collect(device, backup=args.cmd == "backup")
            if args.cmd == "collect":
                emit(asdict(facts))
                return 0
            row = definition(args.library, device, facts)
            if args.cmd == "backup":
                emit({"snapshot": backup.save(device, config, facts=facts)})
                return 0
            records = [(device, facts, row)]
            indirect = args.sink == "diode"
            plan = {
                "sink": args.sink,
                "device": asdict(device),
                "facts": asdict(facts),
                "definition": change.digest(row),
                "url": source.endpoint("NETBOX_URL"),
                "actions": netbox.sync(records, types_only=indirect),
            }
            if indirect:
                plan["diode"] = source.endpoint("DIODE_URL")
                plan["entities"] = len(diode.entities(records))
            if reviewed(args, plan):
                actions = netbox.sync(
                    records, apply=True, types_only=indirect, expected=plan["actions"]
                )
                if indirect:
                    diode.ingest(records)
                emit({"writes": len(actions), "diode_submitted": indirect})
    return 0
