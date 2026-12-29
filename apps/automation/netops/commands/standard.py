"""Switch details NetBox lacks, and the configuration standard: try a change on every switch, propose a new block."""

import re
import tempfile
from pathlib import Path

from connectors.netdisco import connector as netdisco
from netops_inventory.contexts import Invalid

from .. import Refused, branches, observed, standard
from ..hardware import Completion
from ..netbox import NetBox
from . import emit

NAMES = ("hardware", "template", "template-check")


def register(job):
    job("hardware").add_argument("--apply", action="store_true", help="write; without it only report")
    cmd = job("template", target=True)
    cmd.add_argument("--block", required=True)
    cmd.add_argument(
        "--lines", required=True, help="what the lines start with, for example: ntp server"
    )
    cmd.add_argument("--rule", choices=("same", "absent"), required=True)
    cmd.add_argument("--by", default="", help="the Semaphore account the job runs for")
    cmd.add_argument("--who", default="", help="the message of its task")
    cmd = job("template-check")
    cmd.add_argument("--branch", default="")
    cmd.add_argument("--values-of", default="", help="one switch: its values and where each comes from")


def run(args, devices, device):
    try:
        if args.cmd == "template-check" and args.values_of:
            return _values_of(args, devices)
        return _run(args, devices, device)
    except Invalid as error:  # which file and line, and what is wrong there
        raise Refused(str(error)) from None


def _standard(args, folder):
    """Where the standard to look at is: here, or the one of the branch, put into `folder`."""
    if not args.branch:
        return Path(".")
    branches.fetch(args.branch)
    branches.unpack("standards", folder)
    return Path(folder)


def _values_of(args, devices):
    chosen = [device for device in devices if device.name == args.values_of]
    if not chosen:
        raise Refused(f"{args.values_of} is not in the device list")
    with tempfile.TemporaryDirectory() as folder:
        emit(standard.explain(_standard(args, folder), chosen[0], args.library))
    return 0


def _starter(by, who):
    """Whoever started the job: a form in NetBox does it with the account `netbox` and names the person in the message."""
    person = re.match(r"NetBox (\S+): ", who) if by == "netbox" else None
    return person[1] if person else by


def _run(args, devices, device):
    seen = observed.read()
    if args.cmd == "hardware":
        emit(
            Completion(NetBox(args.apply), args.library).run(devices, seen["facts"], netdisco.ports())
            | {"written": args.apply}
        )
        return 0
    configs, facts = seen["configs"], seen["facts"]
    with tempfile.TemporaryDirectory() as folder:
        if args.cmd == "template-check":
            emit(standard.compare(_standard(args, folder), devices, configs, facts, args.library))
            return 0
        if device.name not in configs:
            raise Refused(f"{device.name} has no configuration here yet; wait for its backup")
        absent = args.rule == "absent"
        files = standard.draft(
            Path("."), device.platform, args.block, args.lines, configs[device.name], absent
        )
        now = {path: Path(path).read_text(encoding="utf-8") for path in files if Path(path).is_file()}
        # Try it before proposing it: only this block, on every switch of the platform.
        branches.git("fetch", "-q", "origin", "HEAD")
        branches.unpack("standards", folder)
        for path, content in files.items():
            Path(folder, path).parent.mkdir(parents=True, exist_ok=True)
            Path(folder, path).write_text(content, encoding="utf-8")
        same = [d for d in devices if d.platform == device.platform]
        block = standard.compare(Path(folder), same, configs, facts, args.library)["blocks"][
            f"{device.platform}/{args.block}"
        ]
        what = "may not have" if absent else f"have the lines of {device.name}"
        body = (
            f"Switches {what} that start with `{args.lines}`.\n\n"
            f"Today {block['same']} switches meet this and {block['different']} do not. "
            "Merging changes no switch: it is only compared."
        )
        number, link = branches.propose(
            files,
            f"template-{device.platform}-{args.block}",
            f"Standard: {args.block} on {device.platform}",
            body,
            now,
            _starter(args.by, args.who),
        )
        configlet = files[f"standards/configlets/{device.platform}/{args.block}.j2"]
        emit(
            {
                "proposal": number,
                "link": link,
                "template": configlet.splitlines(),
                "switches": block,
                "first": f"standards/platforms/{device.platform}.yml" not in now,
            }
        )
    return 0
