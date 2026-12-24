"""Tell NetBox what each endpoint is, from an access control system (docs/connectors.md)."""

import json
from collections import Counter
from importlib import import_module
from pathlib import Path

from .. import Refused
from ..netbox import NetBox
from . import emit

NAMES = ("identify",)
SOURCES = ("clearpass",)
BATCH = 1000  # what NetBox takes in one call (netops_netbox/api/views.py)


def register(job):
    cmd = job("identify")
    cmd.add_argument("source", choices=SOURCES)
    cmd.add_argument(
        "--sample", action="store_true", help="the connector's made-up data, not the server"
    )
    cmd.add_argument("--apply", action="store_true", help="write to NetBox; without it only report")


def run(args, devices, device):
    try:
        return _run(args)
    except ValueError as error:
        # Raised by the mapping and the connector's own checks; none of them holds a login.
        raise Refused(str(error)) from None


def _run(args):
    connector = import_module(f"connectors.{args.source}.connector")
    fields = connector.load_mapping()
    if args.sample:
        if args.apply:
            raise ValueError("made-up data is never written")
        text = Path(connector.__file__).with_name("sample.json").read_text(encoding="utf-8")
        rows, absent = json.loads(text), []
    else:
        rows, absent = connector.read(fields)
    records = [record for record in connector.records(rows, fields) if record["mac"]]
    report = {
        "written": args.apply,
        "read": len(rows),
        "without_a_mac": len(rows) - len(records),
        "missing_source_fields": absent,
        "types": dict(Counter(record["category"] or "not known" for record in records).most_common(30)),
    }
    if args.apply:
        api = NetBox(True)
        totals = Counter(found=0, changed=0)
        for start in range(0, len(records), BATCH):
            totals.update(
                api.api(
                    "POST", "plugins/netops/endpoints/identify", json=records[start : start + BATCH]
                )
            )
        report |= {"plugged_in_somewhere": totals["found"], "changed": totals["changed"]}
    emit(report)
    return 0
