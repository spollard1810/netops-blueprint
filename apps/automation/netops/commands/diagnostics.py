"""NetBox shared views, reader groups and the default dashboard (`netops diagnostics`)."""

from pathlib import Path

from netops_inventory.model import load

from .. import diagnostics, netbox
from . import emit, reviewed

NAMES = ("diagnostics",)


def register(job):
    cmd = job("diagnostics", write=True)
    cmd.add_argument("profile", type=Path)
    cmd.add_argument("--section", choices=["views", "access", "home", "defaults"], default="views")


def run(args, devices, device):
    profile = diagnostics.profile(load(args.profile))
    if args.section == "defaults":
        if args.approve:
            raise ValueError("dashboard export is read-only")
        emit(diagnostics.widgets(profile))
        return 0
    api = netbox.NetBox()
    document = diagnostics.plan(api, profile, args.section)
    if reviewed(args, document):
        diagnostics.apply(api, document, args.approve)
        emit({"writes": len(document["actions"])})
    return 0
