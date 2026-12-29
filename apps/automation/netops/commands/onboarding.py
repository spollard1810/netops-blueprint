"""Import a source's devices into NetBox (netops.onboarding)."""

import json
import tempfile
from importlib import import_module
from pathlib import Path

from netops_inventory import onboard
from netops_inventory.source import Refusal

from .. import Refused, branches
from ..netbox import NetBox, every
from ..onboarding import SOURCES, Import
from ..router_details import Details
from . import emit

NAMES = ("onboard",)


def register(job):
    cmd = job("onboard")
    cmd.add_argument("source", choices=SOURCES)
    cmd.add_argument("--settings", type=Path, default=Path("inventory/onboarding.yml"))
    cmd.add_argument(
        "--sample", action="store_true", help="the connector's made-up data, not the server"
    )
    cmd.add_argument(
        "--branch", default="", help="report what the mapping and settings on this Git branch would do"
    )
    cmd.add_argument("--apply", action="store_true", help="write to NetBox; without it only report")


def run(args, devices, device):
    if args.branch:
        if args.apply:
            raise Refused("only what is merged is ever written")
        with tempfile.TemporaryDirectory() as folder:
            args.settings = _from_branch(args.branch, args.source, args.settings, Path(folder))
            return _checked(args, folder)
    return _checked(args)


def _from_branch(branch, source, settings, folder):
    """Put the two reviewed files as they are on `branch` into `folder`. Nothing else of the branch is used."""
    branches.fetch(branch)
    for name, target in (
        (f"inventory/mappings/{source}.yml", f"{source}.yml"),
        (settings.as_posix(), "onboarding.yml"),
    ):
        if (text := branches.text(name)) is not None:
            (folder / target).write_text(text, encoding="utf-8")
    return folder / "onboarding.yml"


def _checked(args, mappings=None):
    if not args.settings.is_file():
        raise Refused(
            f"{args.settings} is missing; copy examples/onboarding.yml there and list your networks"
        )
    try:
        return _run(args, mappings)
    except json.JSONDecodeError:
        raise Refused(
            f"{args.source} answered with something else than data, as the page of a proxy or a sign-in; no writes. Check "
            "its address"
        ) from None
    except (ValueError, Refusal) as error:
        # Raised by the mapping, the settings and the connector's own checks; none of them holds a login. A refusal says
        # only the HTTP status.
        raise Refused(str(error)) from None


def _run(args, mappings=None):
    connector = import_module(f"connectors.{args.source}.connector")
    fields = connector.load_mapping(mappings)
    if args.sample:
        if args.apply:
            raise ValueError("made-up data is never written")
        rows = json.loads(Path(connector.__file__).with_name("sample.json").read_text(encoding="utf-8"))
        absent = []
    else:
        rows, absent = connector.read(fields)
        onboard.check_count(args.settings, args.source, len(rows), writing=args.apply)
    only = onboard.start_with(args.settings)
    placed = onboard.place(connector.records(rows, fields), onboard.networks(args.settings), only)
    bounded, max_moves = onboard.reviewed_limits(args.settings, args.source)
    nb = NetBox(args.apply)
    importer = Import(
        nb,
        args.source,
        args.library,
        move=onboard.source_owns_site(args.settings),
        key=SOURCES[args.source],
        reviewed_additions=bounded or only is not None,
        max_moves=max_moves,
    )
    report = {"written": args.apply, "missing_source_fields": absent, **importer.run(placed)}
    try:
        if hasattr(connector, "details") and not args.sample:
            report["details"] = _details(nb, connector, importer, placed)
    finally:
        emit(report)  # the devices are written: that is said also when their details end in an error
    return 0


def _details(nb, connector, importer, placed):
    """Interfaces, addresses, networks and circuits of the devices that made it into NetBox."""
    held = {d["id"] for d in importer.report["held_back"]}
    known = {
        d["id"]: importer.keys[d["id"]]
        for d in placed["devices"]
        if d["id"] not in held and d["id"] in importer.keys
    }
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
