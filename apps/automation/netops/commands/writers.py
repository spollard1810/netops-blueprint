"""Pushes: plan here; the device write happens only in automation/write/intent.yml.

intent   what was changed in NetBox for one switch, or chosen blocks of the standard (docs/intent-push.md)
firmware the chosen image: copy it, or restart with it (docs/firmware.md)
handover the new owner's login on one switch, and nothing of this company any more (docs/handover.md)
meanwhile what on a switch is from the running job, and what somebody else typed (automation/write/_meanwhile.yml)
"""

import json
import sys

from netops_inventory import firmware as chosen_firmware

from .. import change, firmware, handover, intent, observed
from . import emit

NAMES = ("intent", "handover", "firmware", "firmware-check", "meanwhile")


def register(job):
    cmd = job("intent", target=True, write=True)
    change.writer_arguments(cmd)
    cmd.add_argument(
        "--blocks",
        default="",
        help="blocks of the standard, comma separated (default: ports and VLANs)",
    )
    cmd.add_argument("--passwords", default="", help="again: send lines with a password once more")
    cmd.add_argument(
        "--exact",
        default="",
        help="yes: also replace and remove what the switch has differently in the chosen blocks",
    )
    cmd.add_argument(
        "--change",
        default="",
        help="number of a merged NetBox branch: only the ports and VLANs it changed",
    )
    cmd.add_argument(
        "--record", action="store_true", help="after a push: tell NetBox what the switch has"
    )
    cmd.add_argument(
        "--counting",
        type=int,
        help="before a push: tell NetBox for how many minutes the switch can undo it",
    )
    job("firmware-check")
    job("meanwhile", target=True)
    cmd = job("firmware", target=True, write=True)
    change.writer_arguments(cmd)
    cmd.add_argument("--step", choices=firmware.STEPS, required=True)
    cmd = job("handover", target=True, write=True)
    change.writer_arguments(cmd)
    cmd.add_argument("--user", required=True, help="login name of the new owner")


def run(args, devices, device):
    if args.cmd == "firmware-check":
        emit(firmware.report(devices, observed.read()["facts"], chosen_firmware.rules()))
        return 0
    if args.cmd == "meanwhile":
        emit(change.meanwhile(device.platform, **json.load(sys.stdin)))
        return 0
    if not args.emit_vars:
        raise ValueError("plan and push through automation/write/intent.yml")
    raw = change.observations(args)
    one = None if raw is None else raw[device.name]
    if args.cmd == "firmware":
        emit(firmware.push(device, one, args.step, args.approve, verify=args.verify))
        return 0
    if args.cmd == "handover":
        emit(handover.push(device, one, args.user, args.approve, verify=args.verify))
        return 0
    if args.counting:
        emit(intent.counting(device, args.counting))
        return 0
    if args.record:
        emit(intent.record(device, one))
        return 0
    chosen = {
        "blocks": [b for b in args.blocks.split(",") if b],
        "resend": args.passwords == "again",
        "exact": args.exact == "yes",
        "merged": args.change,
    }
    emit(intent.push(device, one, args.approve, verify=args.verify, **chosen))
    return 0
