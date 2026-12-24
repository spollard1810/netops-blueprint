"""Pushes: plan here; the device write happens only in automation/write/intent.yml.

intent   the NetBox-owned sections of one switch, or chosen blocks of the standard, from what NetBox renders
         (docs/intent-push.md)
handover the new owner's login on one switch, and nothing of this company any more (docs/handover.md)
"""

from .. import change, handover, intent
from . import emit

NAMES = ("intent", "handover")


def register(job):
    cmd = job("intent", target=True, write=True)
    change.writer_arguments(cmd)
    cmd.add_argument(
        "--blocks",
        default="",
        help="blocks of the standard, comma separated (default: ports and VLANs)",
    )
    cmd.add_argument("--passwords", default="", help="again: send lines with a password once more")
    cmd = job("handover", target=True, write=True)
    change.writer_arguments(cmd)
    cmd.add_argument("--user", required=True, help="login name of the new owner")


def run(args, devices, device):
    if not args.emit_vars:
        raise ValueError("plan and push through automation/write/intent.yml")
    raw = change.observations(args)
    one = None if raw is None else raw[device.name]
    if args.cmd == "handover":
        emit(handover.push(device, one, args.user, args.approve, verify=args.verify))
        return 0
    chosen = {"blocks": [b for b in args.blocks.split(",") if b], "resend": args.passwords == "again"}
    emit(intent.push(device, one, args.approve, verify=args.verify, **chosen))
    return 0
