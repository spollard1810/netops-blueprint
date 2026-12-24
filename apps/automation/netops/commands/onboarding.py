"""Import a source's devices into NetBox (netops.onboarding)."""

import json
from importlib import import_module
from pathlib import Path

from netops_inventory import onboard

from .. import Refused
from ..netbox import NetBox
from ..onboarding import Import, every
from ..router_details import Details
from . import emit

NAMES = ("onboard",)
# Source -> the custom field that ties a NetBox device to its record there (gitops/netbox/custom-fields.yml).
SOURCES = {"solarwinds": "orion_key", "ion": "ion_element", "meraki": "meraki_serial"}


def register(job):
    cmd = job("onboard")
    cmd.add_argument("source", choices=SOURCES)
    cmd.add_argument("--settings", type=Path, default=Path("inventory/onboarding.yml"))
    cmd.add_argument(
        "--sample", action="store_true", help="the connector's made-up data, not the server"
    )
    cmd.add_argument("--apply", action="store_true", help="write to NetBox; without it only report")


def run(args, devices, device):
    if not args.settings.is_file():
        raise Refused(
            f"{args.settings} is missing; copy examples/onboarding.yml there and list your networks"
        )
    try:
        return _run(args)
    except ValueError as error:
        # Raised by the mapping, the settings and the connector's own checks; none of them holds a login.
        raise Refused(str(error)) from None


def _run(args):
    connector = import_module(f"connectors.{args.source}.connector")
    fields = connector.load_mapping()
    if args.sample:
        if args.apply:
            raise ValueError("made-up data is never written")
        rows = json.loads(Path(connector.__file__).with_name("sample.json").read_text(encoding="utf-8"))
        absent = []
    else:
        rows, absent = connector.read(fields)
    placed = onboard.place(
        connector.records(rows, fields),
        onboard.networks(args.settings),
        onboard.start_with(args.settings),
    )
    nb = NetBox(args.apply)
    importer = Import(
        nb,
        args.source,
        args.library,
        move=onboard.source_owns_site(args.settings),
        key=SOURCES[args.source],
    )
    report = {"written": args.apply, "missing_source_fields": absent, **importer.run(placed)}
    if hasattr(connector, "details") and not args.sample:
        report["details"] = _details(nb, connector, importer, placed)
    emit(report)
    return 0


def _details(nb, connector, importer, placed):
    """Interfaces, addresses, networks and circuits of the devices that made it into NetBox."""
    known = {d["id"]: importer.keys[d["id"]] for d in placed["devices"] if d["id"] in importer.keys}
    writer = Details(nb, every)
    failed = {}
    for number, network, reason in connector.details(known):
        name = known[number]["name"]
        try:
            if reason:
                raise ValueError(reason)
            writer.run(known[number], network)
        except (ValueError, RuntimeError) as error:
            failed[name] = str(error)
    return {"changes": writer.changes, "notes": writer.notes, "not_read": failed}
