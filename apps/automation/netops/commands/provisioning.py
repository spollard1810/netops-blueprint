"""Change tickets for new devices, SolarWinds enrollment, offline fact validation and snippet rendering."""

from pathlib import Path

import yaml

from connectors.solarwinds import connector as swis
from netops_inventory import source
from netops_inventory.model import Facts, load

from .. import change, provision, solarwinds
from ..catalog import components, definition
from ..snippets import render
from . import emit

NAMES = ("solarwinds", "register", "identity", "solarwinds-add", "validate", "render")


def register(job):
    job("solarwinds", sample=True)
    for name in ("register", "identity", "solarwinds-add"):
        cmd = job(name, write=True)
        cmd.add_argument("ticket", type=Path)
        if name == "solarwinds-add":
            cmd.add_argument("--netbox-id", type=int)
        if name == "identity":
            change.writer_arguments(cmd)
    job("validate").add_argument("facts", type=Path)
    job("render", target=True).add_argument("recipe", type=Path)


def run(args, devices, device):
    match args.cmd:
        case "register" | "identity" | "solarwinds-add":
            order, hardware = provision.read(args.ticket, devices, args.library)
            if args.cmd == "register":
                emit(provision.register(order, hardware, args.approve))
            elif args.cmd == "identity":
                raw = change.observations(args)
                one = None if raw is None else raw[order.device.name]
                emit(
                    provision.identity(
                        order, hardware, args.library, args.approve, one, verify=args.verify
                    )
                )
            else:
                emit(
                    solarwinds.enroll(
                        order, hardware, devices, args.approve, expected_device_id=args.netbox_id
                    )
                )
        case "solarwinds":
            devices = [d for d in devices if d.source_id]
            raw = load(args.sample) if args.sample else swis.approved_nodes(devices)
            print(yaml.safe_dump(source.proposal(devices, raw), sort_keys=False), end="")
        case "validate":
            raw = load(args.facts)
            if raw.keys() != {d.name for d in devices}:
                raise ValueError("facts and inventory selections differ")
            serials = set()
            for d in devices:
                facts = Facts(**raw[d.name])
                row = definition(args.library, d, facts)
                if facts.serial in serials:
                    raise ValueError("duplicate serial")
                serials.add(facts.serial)
                print(d.name, d.platform, row["slug"], sum(1 for _ in components(row)), "templates")
        case "render":
            print(render(Path("snippets"), device, args.recipe))
    return 0
