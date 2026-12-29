import argparse
import sys
from importlib import import_module
from pathlib import Path

from netops import Refused
from netops_inventory.model import inventory
from netops_inventory.placement import Hold

# Command modules (netops/commands/<name>.py); each lists the subcommands it owns in NAMES.
MODULES = (
    "provisioning",
    "onboarding",
    "standard",
    "archive",
    "policy",
    "writers",
    "actions",
    "cameras",
    "diagnostics",
)


def _module(name):
    return import_module(f"netops.commands.{name}")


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

    for name in MODULES:
        _module(name).register(job)
    return root


def run(args):
    # The import fills NetBox, which writes the device list: on a new installation there is none yet.
    devices = [] if args.cmd == "onboard" else inventory(args.inventory)
    device = None
    if hasattr(args, "name"):
        matches = [d for d in devices if d.name == args.name]
        if not matches:
            raise ValueError("device not in approved inventory")
        device = matches[0]
    owner = next(m for m in map(_module, MODULES) if args.cmd in m.NAMES)
    return owner.run(args, devices, device)


def main():
    args = parser().parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        return 130
    except (Refused, Hold) as exc:
        print(f"{args.cmd} refused: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Transport and template exceptions can contain credentials or device output.
        print(
            f"{args.cmd} failed ({type(exc).__name__}); check inputs, identity and service logs",
            file=sys.stderr,
        )
        return 1
