"""Import a source's devices into NetBox (netops.onboarding)."""

import json
import re
import subprocess
import tempfile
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
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", branch) or ".." in branch:
        raise Refused("invalid branch name")

    def git(*command):
        done = subprocess.run(["git", *command], capture_output=True, text=True, timeout=60)
        return done.stdout if done.returncode == 0 else None

    if git("fetch", "-q", "--depth=1", "origin", f"refs/heads/{branch}") is None:
        raise Refused(f"there is no branch {branch} in Gitea")
    for name, target in (
        (f"inventory/mappings/{source}.yml", f"{source}.yml"),
        (settings.as_posix(), "onboarding.yml"),
    ):
        if (text := git("show", f"FETCH_HEAD:{name}")) is not None:
            (folder / target).write_text(text, encoding="utf-8")
    return folder / "onboarding.yml"


def _checked(args, mappings=None):
    if not args.settings.is_file():
        raise Refused(
            f"{args.settings} is missing; copy examples/onboarding.yml there and list your networks"
        )
    try:
        return _run(args, mappings)
    except ValueError as error:
        # Raised by the mapping, the settings and the connector's own checks; none of them holds a login.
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
