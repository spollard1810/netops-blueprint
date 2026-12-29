"""port   one action on one switch port; the switch is only touched by automation/write/port.yml."""

from .. import actions, change
from . import emit

NAMES = ("port",)


def register(job):
    cmd = job("port", target=True)
    cmd.add_argument("--action", required=True, choices=("show", "bounce", "poe", "cable"))
    cmd.add_argument("--port", required=True)
    cmd.add_argument("--by", default="", help="the Semaphore account that started the job")
    cmd.add_argument("--who", default="", help="the person, as the task's message says")
    cmd.add_argument("--before", help="fingerprint of the port's lines before the change")
    cmd.add_argument("--done", action="store_true", help="note in the journal that it worked")
    cmd.add_argument("--failed", action="store_true", help="note in the journal that it did not work")
    change.writer_arguments(cmd)


def run(args, devices, device):
    if args.done or args.failed:
        outcome, kind = ("worked", "success") if args.done else ("did not work", "warning")
        note = f"{args.action} {outcome}, by {actions.actor(args.by, args.who)}"
        actions.Journal(device, args.port).write(note, kind)
        return 0
    raw = change.observations(args)
    emit(
        actions.decide(
            device,
            args.action,
            args.port,
            None if raw is None else raw[device.name],
            by=args.by,
            who=args.who,
            before=args.before,
        )
    )
    return 0
