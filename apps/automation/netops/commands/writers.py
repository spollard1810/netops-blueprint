"""Device writers: plan here; the device write happens only in automation/write/*.yml.

change   one interface description from changes/<ticket>.yml (automation/write/interface-description.yml)
intent   the NetBox-owned sections of one switch, from what NetBox renders (automation/write/intent.yml)
"""

from pathlib import Path

from .. import change, intent
from . import emit

NAMES = ("change", "intent")


def register(job):
    cmd = job("change", target=True, write=True)
    cmd.add_argument("file", type=Path)
    change.writer_arguments(cmd)
    cmd = job("intent", target=True, write=True)
    change.writer_arguments(cmd)


def run(args, devices, device):
    if args.cmd == "intent":
        if not args.emit_vars:
            raise ValueError("plan and push through automation/write/intent.yml")
        raw = change.observations(args)
        one = None if raw is None else raw[device.name]
        emit(intent.push(device, one, args.approve, verify=args.verify))
        return 0
    plan = change.plan(device, args.file)
    if args.emit_vars:
        raw = change.observations(args)
        one = None if raw is None else raw[device.name]
        emit(change.description(device, plan, one, args.approve, verify=args.verify))
    elif args.approve or args.verify or args.observed:
        raise ValueError("apply through automation/write/interface-description.yml")
    else:
        emit({"plan": plan, "sha256": change.digest(plan)})
    return 0
