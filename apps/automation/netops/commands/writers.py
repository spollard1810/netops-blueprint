"""Interface descriptions: plan here; the device write happens only in automation/write/interface-description.yml."""

from pathlib import Path

from .. import change
from . import emit

NAMES = ("change",)


def register(job):
    cmd = job("change", target=True, write=True)
    cmd.add_argument("file", type=Path)
    change.writer_arguments(cmd)


def run(args, devices, device):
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
