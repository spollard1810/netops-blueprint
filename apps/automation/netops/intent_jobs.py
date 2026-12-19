"""Separate offline assessment, review artifacts, NetBox setup and narrow change entry points."""

import json
import os
from collections import Counter, defaultdict
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

import pyrage
import yaml

from netops_inventory.model import identifier, load

from . import assessment, backup, change, intent, intent_change, intent_netbox, netbox


def register(job):
    job("intent-filters", write=True)
    for name in ("preview", "publish", "audit", "report", "adopt", "change", "fleet"):
        command = job("intent-" + name, target=name != "fleet", write=name in ("publish", "change"))
        command.add_argument("policy", type=Path)
        if name in ("audit", "report", "adopt"):
            command.add_argument("observed")
        if name in ("audit", "report", "fleet"):
            command.add_argument("--cache", type=Path)
        if name == "change":
            command.add_argument("ticket", type=Path)
            change.writer_arguments(command)
        if name == "fleet":
            command.add_argument("revisions", type=Path)
            command.add_argument("--site")
        if name in ("adopt", "fleet"):
            command.add_argument("--candidate", type=Path, required=name == "adopt")


def encrypted_candidate(path, value):
    if path.suffix != ".age":
        raise ValueError("use .age for private proposals")
    data = pyrage.encrypt(yaml.safe_dump(value, sort_keys=True).encode(), backup.recipients())
    with path.open("xb") as stream:
        stream.write(data)


def audit(device, spec, revision, directory):
    if directory:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return assessment.evaluate(
        device, spec, revision, cache=directory / (device.name + ".json") if directory else None
    )


def proposed(device, spec, revision):
    evidence = assessment.evidence(device, spec, revision)
    result = assessment.compare(spec, revision, evidence, datetime.now(UTC))
    if result["status"] in {"unknown", "stale", "unsupported"}:
        raise ValueError("unusable observation")
    return assessment.candidate(spec, evidence[revision][1])


def fleet(devices, args):
    read = cache(load)
    pins = read(args.policy)["devices"]
    revisions = load(args.revisions)
    if not isinstance(revisions, dict):
        raise ValueError("expected device to archive mapping")
    targets = {
        d.name: d
        for d in devices
        if d.name in pins and (not args.site or d.site == identifier(args.site))
    }
    if not targets or revisions.keys() - targets.keys() or pins.keys() - {d.name for d in devices}:
        raise ValueError("scope mismatch")
    rows = []
    patterns = defaultdict(Counter)
    for name, device in targets.items():
        if pins[name]["stage"] in intent.STAGES[:2] or device.platform in {"aruba-wlc", "aruba-ap"}:
            rows.append(
                {
                    "device": name,
                    "site": device.site,
                    "status": "unsupported" if device.platform.startswith("aruba-") else "unmanaged",
                }
            )
            continue
        spec = intent.resolve(device, args.policy, read=read)
        if not revisions.get(name):
            rows.append(assessment.report(spec, None))
            continue
        rev = revisions[name]
        row = audit(device, spec, rev, args.cache)
        rows.append(row)
        if args.candidate and row["status"] not in {"unknown", "stale", "unsupported"}:
            data = proposed(device, spec, rev)
            for domain, value in data.items():
                if domain not in ("hostname", "interfaces"):
                    patterns[device.site, domain][json.dumps(assessment.normalize(domain, value))] += 1
    if args.candidate:
        encrypted_candidate(
            args.candidate,
            [
                {
                    "site": site,
                    "resource": domain,
                    "patterns": [
                        {"value": json.loads(k), "count": count} for k, count in counts.most_common()
                    ],
                }
                for (site, domain), counts in patterns.items()
            ],
        )
    return {"sites": assessment.summarize(rows), "devices": rows}


def run(devices, device, args):
    # Device logins belong to the playbook's machine credential and never reach netops.
    if any(
        os.getenv(key) for key in ("DEVICE_PASSWORD", "DEVICE_USER", "PANOS_API_KEY", "ION_TOKEN")
    ) or (os.getenv("INTENT_CANARY") and (args.cmd != "intent-change" or not args.approve)):
        raise ValueError("detach device credentials")
    if args.cmd == "intent-fleet":
        return fleet(devices, args)
    if args.cmd == "intent-filters":
        api = netbox.NetBox()
        doc = intent_netbox.filters(api)
    else:
        spec = intent.resolve(device, args.policy)
        if args.cmd == "intent-preview":
            return {k: spec[k] for k in ("revision", "rendered", "protected", "unsupported")}
        if args.cmd == "intent-audit":
            return audit(device, spec, args.observed, args.cache)
        if args.cmd == "intent-adopt":
            data = proposed(device, spec, args.observed)
            encrypted_candidate(args.candidate, data)
            return {"review": "candidate only", "device": device.name, "domains": sorted(data)}
        api = netbox.NetBox()
        if args.cmd == "intent-report":
            result = audit(device, spec, args.observed, args.cache)
            try:
                intent_netbox.verify(api, spec)
            except (ValueError, RuntimeError):
                result = assessment.report(spec, args.observed, result["captured"])
            result["writes"] = intent_netbox.publish(api, spec, result)
            return result
        if args.cmd == "intent-change":
            request = load(args.ticket)
            if args.ticket.stem != request["ticket"]:
                raise ValueError("ticket mismatch")
            raw = change.observations(args)
            return intent_change.run(
                api, devices, device, spec, request, args.approve, args.library, raw, args.verify
            )
        if args.cmd != "intent-publish":
            raise ValueError("unrecognized intent job")
        doc = intent_netbox.plan(api, spec)
    if not args.approve:
        return {"plan": doc, "sha256": change.digest(doc)}
    return intent_netbox.apply(api, doc, args.approve, spec if args.cmd == "intent-publish" else None)
