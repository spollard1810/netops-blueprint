"""See what a source returns and what the mapping makes of it. Reads only; writes nothing.

python -m connectors check solarwinds [--sample] [--rows 5]

--sample uses the made-up answer in the connector's folder instead of the real server.
"""

import argparse
import json
from collections import Counter
from importlib import import_module
from pathlib import Path

from netops_inventory import mapping, onboard

ONBOARDING = Path("inventory/onboarding.yml")


def check(name, *, sample=False, rows=5, onboarding=ONBOARDING):
    """Report for one source whose connector offers FIELDS, load_mapping, read and records."""
    connector = import_module(f"connectors.{name}.connector")
    fields = connector.load_mapping()
    if sample:
        found, absent = (
            json.loads(Path(connector.__file__).with_name("sample.json").read_text("utf-8")),
            [],
        )
    else:
        found, absent = connector.read(fields)
    records = connector.records(found, fields)
    report = {
        "read": len(found),
        "not_in_source": absent,
        "never_filled": sorted(f for f in connector.FIELDS if not any(record[f] for record in records)),
        "examples": [
            {
                "source": {
                    path: mapping.lookup(row, path) for path in fields.sources() if path not in absent
                },
                "ours": record,
            }
            for row, record in list(zip(found, records, strict=True))[:rows]
        ],
    }
    if connector.FIELDS == onboard.FIELDS and onboarding.exists():
        placed = onboard.place(records, onboard.networks(onboarding))
        report["devices_per_site"] = Counter(device["site"] for device in placed["devices"])
        report["held_back"] = {
            d["name"] or d["id"]: d["blocking"] for d in placed["devices"] if d["blocking"]
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=["check"])
    parser.add_argument("source")
    parser.add_argument("--sample", action="store_true")
    parser.add_argument("--rows", type=int, default=5)
    args = parser.parse_args()
    print(json.dumps(check(args.source, sample=args.sample, rows=args.rows), indent=2, default=str))
