"""Switch details NetBox lacks, and the configuration standard: try a change on every switch, propose a new block."""

import tempfile
from pathlib import Path

from connectors.netdisco import connector as netdisco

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
    job("template-check").add_argument("--branch", default="")


def run(args, devices, device):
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
            root = Path(".")
            if args.branch:
                branches.fetch(args.branch)
                branches.unpack("standards", folder)
                root = Path(folder)
            emit(standard.compare(root, devices, configs, facts))
            return 0
        if device.name not in configs:
            raise Refused(f"{device.name} has no configuration here yet; wait for its backup")
        absent = args.rule == "absent"
        files = standard.draft(
            Path("."), device.platform, args.block, args.lines, configs[device.name], absent
        )
        # Try it before proposing it: only this block, on every switch of the platform.
        branches.git("fetch", "-q", "origin", "HEAD")
        branches.unpack("standards", folder)
        for path, content in files.items():
            Path(folder, path).write_text(content, encoding="utf-8")
        same = [d for d in devices if d.platform == device.platform]
        block = standard.compare(Path(folder), same, configs, facts)["blocks"][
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
        )
        configlet = files[f"standards/configlets/{device.platform}/{args.block}.j2"]
        emit({"proposal": number, "link": link, "template": configlet.splitlines(), "switches": block})
    return 0
