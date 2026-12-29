"""Aruba ClearPass: what each endpoint is (camera, phone, printer, ...), from the syslog it sends.

ClearPass is never asked anything. The syslog receiver (deploy/compose/syslog/syslog-ng.conf) keeps the last messages in files; this
reads those files. Which field means what is in mapping.yml.
"""

import os
import re
from datetime import datetime
from pathlib import Path

from netops_inventory import mapping
from netops_inventory.endpoints import IDENTITY, normalize

FIELDS = IDENTITY
FILES = Path("/srv/syslog")
MAC = "Endpoint.MAC-Address"
# In CEF ("Common Event Format") a few fields have names of their own; the others come with a label: cs3=... cs3Label=...
NAMES = {
    "dmac": MAC,
    "dst": "Endpoint.IP-Address",
    "ArubaClearpassEndpointStatus": "Endpoint.Status",
}
KEY = re.compile(r"(?:^|\s)([A-Za-z][\w.-]*)=")  # in a value ClearPass writes \= for =
# Kept in a row next to ClearPass's columns: its own time of the message, the newest message alone, and its arrival.
REPORTED, LATEST, COLLECTED = "_reported", "_latest", "_collected"


def parse(message):
    """One syslog message as {ClearPass's column name: value}, or None when it is no endpoint message in CEF."""
    _, found, event = message.partition("CEF:")
    head = re.split(r"(?<!\\)\|", event, maxsplit=7)
    if not found or len(head) < 8 or head[5].strip() != "Endpoints":
        return None
    _, *found = KEY.split(head[7])
    pairs = {
        key: re.sub(r"\\(.)", r"\1", value).strip()
        for key, value in zip(found[::2], found[1::2], strict=True)
    }
    row = {NAMES[key]: value for key, value in pairs.items() if key in NAMES}
    row |= {label: pairs.get(key[:-5], "") for key, label in pairs.items() if key.endswith("Label")}
    if "rt" in pairs:
        row[REPORTED] = pairs["rt"]
    return row if row.get(MAC) else None


def load_mapping(overrides=None):
    path = Path(__file__).with_name("mapping.yml")
    return mapping.read(path, "clearpass", overrides).require("mac")


def files():
    """What has been received, oldest first: one file per hour, of the last day."""
    found = []
    for path in Path(os.getenv("NETOPS_SYSLOG", FILES)).glob("clearpass*"):
        try:
            found.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            continue
    return [path for _, path in sorted(found)]


def stamp(line):
    """When the receiver got a message: the time syslog-ng.conf puts in front of it, or None without one."""
    try:
        arrived = datetime.fromisoformat(line.partition(" ")[0])
    except ValueError:
        return None
    return arrived if arrived.tzinfo else None


def read(fields):
    """(what the kept messages say about each MAC address, mapped fields none of them has)"""
    rows, received = {}, 0
    for path in files():
        try:
            with open(path, encoding="utf-8", errors="replace") as lines:
                for line in lines:
                    received += 1
                    if row := parse(line):
                        # A later message wins, but what it leaves empty is still known from before.
                        known = rows.setdefault(normalize(row[MAC]), {})
                        known.update({name: value for name, value in row.items() if value})
                        known[LATEST], known[COLLECTED] = row, stamp(line)
        except FileNotFoundError:
            continue
    rows.pop(None, None)
    if received and not rows:
        raise ValueError(
            f"{received} messages arrived, but none is an endpoint message in CEF format; check the export filter in "
            "ClearPass (connectors/clearpass/README.md)"
        )
    seen = {name for row in rows.values() for name in row}
    return list(rows.values()), [path for path in fields.sources() if rows and path not in seen]


def records(rows, fields):
    """The rows in our terms (netops_inventory.endpoints.IDENTITY)."""
    return [
        {name: fields.get(name, row) for name in FIELDS} | {"mac": normalize(fields.get("mac", row))}
        for row in rows
    ]


def provenance(rows, fields):
    """For each of `rows`: when the newest message about that MAC arrived ("collected", None if unknown), ClearPass's own
    time in it ("reported") and which of our names it did not carry ("omitted")."""
    result = []
    for row in rows:
        latest = row.get(LATEST, row)
        result.append(
            {
                "collected": row.get(COLLECTED),
                "reported": latest.get(REPORTED, ""),
                "omitted": [name for name in FIELDS if name != "mac" and not fields.get(name, latest)],
            }
        )
    return result
