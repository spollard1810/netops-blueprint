import argparse
import json
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import yaml

from netops_inventory import cameras, connectivity, netdisco, registry, source, swis
from netops_inventory.model import Facts, inventory, load

from . import (
    backup,
    bootstrap,
    camera_sync,
    change,
    collectors,
    config_diff,
    diagnostics,
    diode,
    maintenance,
    netbox,
    oxidized,
    profiles,
    provision,
    qualification,
    recorders,
    refresh,
    site_map,
    solarwinds,
    topology,
)
from .catalog import components, definition
from .snippets import render


def parser():
    root = argparse.ArgumentParser(prog="netops")
    root.add_argument("--inventory", type=Path, required=True)
    root.add_argument("--library", type=Path, default=Path("catalog"))
    cmds = root.add_subparsers(dest="cmd", required=True)

    def job(name, *, target=False, write=False, sample=False):
        cmd = cmds.add_parser(name)
        if target:
            cmd.add_argument("name")
        if write:
            cmd.add_argument("--approve", metavar="PLAN_SHA256")
        if sample:
            cmd.add_argument("--sample", type=Path)
        return cmd

    from .intent_jobs import register

    register(job)
    job("solarwinds", sample=True)
    for name in ("register", "identity", "solarwinds-add"):
        cmd = job(name, write=True)
        cmd.add_argument("ticket", type=Path)
        if name == "solarwinds-add":
            cmd.add_argument("--netbox-id", type=int)
        if name == "identity":
            change.writer_arguments(cmd)
    cmd = job("config-diff", target=True)
    cmd.add_argument("before")
    cmd.add_argument("after")
    cmd.add_argument("--output", type=Path)
    cmd = job("compliance", target=True)
    cmd.add_argument("policy", type=Path)
    cmd.add_argument("observed")
    for name in ("hardware-matrix", "profile-preview"):
        cmd = job(name, target=name == "profile-preview")
        cmd.add_argument("facts", type=Path)
        cmd.add_argument("policy", type=Path)
    cmd = job("impact", target=True)
    cmd.add_argument("policy", type=Path)
    cmd.add_argument("snapshot", type=Path)
    job("site-source").add_argument("directory", type=Path)
    job("site-image", write=True).add_argument("directory", type=Path)
    job("site-check").add_argument("policy", type=Path)
    cmd = job("bootstrap", write=True)
    cmd.add_argument("policy", type=Path)
    cmd.add_argument("--site")
    scope = cmd.add_mutually_exclusive_group(required=True)
    scope.add_argument("--facts", type=Path)
    scope.add_argument("--asset", help="one switch of an approved wave; applied by automation/write")
    change.writer_arguments(cmd)
    cmd = job("refresh", target=True)
    cmd.add_argument("policy", type=Path)
    cmd.add_argument("--site", required=True)
    cmd.add_argument("--reason", choices=["operator", "event", "gateway"], default="operator")
    job("validate").add_argument("facts", type=Path)
    job("collect", target=True)
    job("backup", target=True)
    job("oxidized-targets")
    job("archive-store", target=True).add_argument("file", type=Path)
    job("sync", target=True, write=True).add_argument(
        "--sink", choices=["netbox", "diode"], default="netbox"
    )
    job("render", target=True).add_argument("recipe", type=Path)
    cmd = job("change", target=True, write=True)
    cmd.add_argument("file", type=Path)
    change.writer_arguments(cmd)
    cmd = job("mac", sample=True)
    cmd.add_argument("value")
    cmd.add_argument("--watch", action="store_true")
    job("cameras", sample=True).add_argument("registry", type=Path)
    job("nvr-check").add_argument("registry", type=Path)
    cmd = job("diagnostics", write=True)
    cmd.add_argument("profile", type=Path)
    cmd.add_argument("--section", choices=["views", "access", "home", "defaults"], default="views")
    for operation in ("camera-preflight", "camera-sync"):
        cmd = job(operation, write=operation == "camera-sync")
        cmd.add_argument("registry", type=Path)
        cmd.add_argument("recorder")
    cmd = job("camera-http")
    cmd.add_argument("registry", type=Path)
    cmd.add_argument("annotation")
    cmd = job("nvr-pull")
    cmd.add_argument("registry", type=Path)
    cmd.add_argument("recorder")
    job("neighbors", sample=True).add_argument("--site")
    cmd = job("diagram")
    cmd.add_argument("links", type=Path)
    cmd.add_argument("layout", type=Path)
    job("cables", write=True).add_argument("links", type=Path)
    return root


def emit(value):
    print(json.dumps(value, indent=2, sort_keys=True), flush=True)


def reviewed(args, document):
    if not args.approve:
        emit({"plan": document, "sha256": change.digest(document)})
        return False
    change.authorize(document, args.approve)
    return True


def run(args):
    devices = inventory(args.inventory)
    device = None
    if hasattr(args, "name"):
        matches = [d for d in devices if d.name == args.name]
        if not matches:
            raise ValueError("device not in approved inventory")
        device = matches[0]
    if args.cmd.startswith("intent-"):
        from .intent_jobs import run as intent_run

        result = intent_run(devices, device, args)
        emit(result)
        if args.cmd in ("intent-report", "intent-audit", "intent-fleet"):
            if any(
                row["status"] not in {"compliant", "exception"}
                for row in result.get("devices", [result])
            ):
                return 2
        return 0
    match args.cmd:
        case "register" | "identity" | "solarwinds-add":
            order, hardware = provision.read(args.ticket, devices, args.library)
            if args.cmd == "register":
                emit(provision.register(order, hardware, args.approve))
            elif args.cmd == "identity":
                raw = change.observations(args)
                one = None if raw is None else raw[order.device.name]
                emit(
                    provision.identity(
                        order, hardware, args.library, args.approve, one, verify=args.verify
                    )
                )
            else:
                emit(
                    solarwinds.enroll(
                        order, hardware, devices, args.approve, expected_device_id=args.netbox_id
                    )
                )
        case "config-diff":
            emit(config_diff.compare(device, args.before, args.after, args.output))
        case "compliance":
            result = config_diff.compliance(device, load(args.policy), args.observed)
            emit(result)
            if result["status"] == "drift":
                return 2
        case "hardware-matrix":
            rows = qualification.matrix(devices, load(args.facts), load(args.policy), args.library)
            emit(rows)
            if any(row["pending"] and row["devices"] for row in rows):
                return 2
        case "profile-preview":
            facts = load(args.facts)[device.name]
            definition(args.library, device, Facts(**facts))
            emit(profiles.preview(device, facts, load(args.policy)))
        case "impact":
            emit(
                maintenance.report(
                    devices, load(args.policy), load(args.snapshot), device.name, datetime.now(UTC)
                )
            )
        case "site-source":
            print(site_map.render(devices, args.directory), end="")
        case "site-image":
            emit(site_map.publish(netbox.NetBox(), devices, args.directory, args.approve))
        case "site-check":
            policy, _ = bootstrap.site(devices, args.policy)
            if policy["site"] != args.policy.stem:
                raise ValueError("site must match filename")
            emit({"site": policy["site"], "members": len(policy["switches"])})
        case "bootstrap" | "refresh":
            policy, scope = bootstrap.site(devices, args.policy)
            if args.site != policy["site"] and (args.site or not getattr(args, "facts", None)):
                raise ValueError("site does not match policy")
            if args.cmd == "refresh":
                if policy["mode"] != "live" or device.name not in policy["switches"]:
                    raise ValueError("outside approved collection scope")
                bootstrap.admitted(device, policy["switches"][device.name])
                emit(refresh.enqueue(device, policy["switches"][device.name], args.reason))
            elif args.facts:
                if args.approve:
                    raise ValueError("offline assessment cannot be applied")
                emit(bootstrap.assessment(policy, scope, load(args.facts), args.library))
            else:
                emit(
                    bootstrap.execute(
                        policy,
                        scope,
                        args.library,
                        args.asset,
                        change.observations(args),
                        args.approve,
                        verify=args.verify,
                    )
                )
        case "solarwinds":
            raw = load(args.sample) if args.sample else swis.approved_nodes(devices)
            print(yaml.safe_dump(source.proposal(devices, raw), sort_keys=False), end="")
        case "validate":
            raw = load(args.facts)
            if raw.keys() != {d.name for d in devices}:
                raise ValueError("facts and inventory selections differ")
            serials = set()
            for d in devices:
                facts = Facts(**raw[d.name])
                row = definition(args.library, d, facts)
                if facts.serial in serials:
                    raise ValueError("duplicate serial")
                serials.add(facts.serial)
                print(d.name, d.platform, row["slug"], sum(1 for _ in components(row)), "templates")
        case "collect" | "backup" | "sync":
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
        case "oxidized-targets":
            print(oxidized.targets(devices), end="")
        case "archive-store":
            emit({"snapshot": oxidized.store(device, args.file, args.library)})
        case "render":
            print(render(Path("snippets"), device, args.recipe))
        case "change":
            plan = change.plan(device, args.file)
            if args.emit_vars:
                raw = change.observations(args)
                one = None if raw is None else raw[device.name]
                emit(change.description(device, plan, one, args.approve, verify=args.verify))
            elif args.approve or args.verify or args.observed:
                raise ValueError("apply through automation/write/interface-description.yml")
            else:
                emit({"plan": plan, "sha256": change.digest(plan)})
        case "mac":
            while True:
                emit(netdisco.history(args.value, devices, args.sample))
                if not args.watch:
                    break
                time.sleep(15)
        case "camera-http":
            emit(connectivity.diagnostic(devices, args.registry, args.annotation))
        case "diagnostics":
            profile = diagnostics.profile(load(args.profile))
            if args.section == "defaults":
                if args.approve:
                    raise ValueError("dashboard export is read-only")
                emit(diagnostics.widgets(profile))
                return 0
            api = netbox.NetBox()
            document = diagnostics.plan(api, profile, args.section)
            if reviewed(args, document):
                diagnostics.apply(api, document, args.approve)
                emit({"writes": len(document["actions"])})
        case "camera-preflight":
            report = camera_sync.preflight(
                netbox.NetBox(), devices, registry.read(args.registry, devices), args.recorder
            )
            emit(report)
            if report["blocked"]:
                return 2
        case "camera-sync":
            api = netbox.NetBox()
            data = camera_sync.plan(api, devices, registry.read(args.registry, devices), args.recorder)
            document = {"url": api.url, **data}
            if args.approve:
                camera_sync.publish(api, document, args.approve)
                emit({k: len(v) for k, v in data.items() if isinstance(v, list)})
            else:
                if data.get("missing"):
                    emit({"blocked": True, "missing": data["missing"]})
                    return 2
                emit({"plan": document, "sha256": change.digest(document)})
        case "nvr-check":
            entries = registry.read(args.registry, devices)
            report = recorders.verify(entries["recorders"])
            emit(report)
            if report["conflicts"]:
                return 2
        case "nvr-pull":
            emit(cameras.pull(args.registry, args.recorder))
        case "cameras":
            rows = cameras.report(devices, args.registry, args.sample)
            emit(rows)
            if any(r["issues"] for r in rows):
                return 2
        case "neighbors":
            scope = [d for d in devices if not args.site or d.site == args.site]
            if not scope:
                raise ValueError("unknown site")
            print(yaml.safe_dump(netdisco.neighbors(scope, args.sample), sort_keys=False), end="")
        case "diagram":
            print(topology.diagram(devices, load(args.links), load(args.layout)))
        case "cables":
            links = load(args.links)
            plan = {
                "links": links,
                "url": source.endpoint("NETBOX_URL"),
                "actions": topology.cables(devices, links),
            }
            if reviewed(args, plan):
                emit(topology.cables(devices, links, apply=True, expected=plan["actions"]))
    return 0


def main():
    args = parser().parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        # Transport and template exceptions can contain credentials or device output.
        print(
            f"{args.cmd} failed ({type(exc).__name__}); check inputs, identity and service logs",
            file=sys.stderr,
        )
        return 1
