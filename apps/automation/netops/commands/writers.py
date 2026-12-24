"""NetBox intent push: plan here; the device write happens only in automation/write/intent.yml.

intent   the NetBox-owned sections of one switch, or chosen blocks of the standard, from what NetBox renders
         (docs/intent-push.md)
"""

from .. import change, intent
from . import emit

NAMES = ("intent",)


def register(job):
    cmd = job("intent", target=True, write=True)
    change.writer_arguments(cmd)
    cmd.add_argument(
        "--blocks",
        default="",
        help="blocks of the standard, comma separated (default: ports and VLANs)",
    )
    cmd.add_argument("--passwords", default="", help="again: send lines with a password once more")


def run(args, devices, device):
    if not args.emit_vars:
        raise ValueError("plan and push through automation/write/intent.yml")
    raw = change.observations(args)
    one = None if raw is None else raw[device.name]
    chosen = {"blocks": [b for b in args.blocks.split(",") if b], "resend": args.passwords == "again"}
    emit(intent.push(device, one, args.approve, verify=args.verify, **chosen))
    return 0
