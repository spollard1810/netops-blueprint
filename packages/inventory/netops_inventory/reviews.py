"""Reviewed settings, never surveys. Windows restrict intent writes; exceptions are display-only."""

import re
from datetime import UTC, date, datetime
from pathlib import Path

from . import firmware
from .model import identifier, label, load


def _entries(path, fields, optional=frozenset()):
    entries = load(path)
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected a list")
    for row in entries:
        if not isinstance(row, dict) or not fields <= row.keys() <= fields | optional:
            expected = ", ".join(sorted(fields))
            if optional:
                expected += f" (optional: {', '.join(sorted(optional))})"
            raise ValueError(f"{path}: expected {expected}")
        identifier(row["device"])
        for key in ("serial", "owner", *sorted(optional & row.keys() - LIMITS)):
            if label(row[key]) != row[key]:
                raise ValueError(f"{path}: remove spaces around {key}")
        if not re.fullmatch(r"CHG-[0-9]+", str(row["ticket"])):
            raise ValueError(f"{path}: expected a CHG- ticket number")
        yield row


LIMITS = {"max_commands", "max_removals"}


def windows(path):
    """One interval per switch. A switch without one can be planned, and nothing is sent to it.
    `failure_domain` and `stop_owner` are needed to send to more than one switch in a run (netops.intent)."""
    if not path.exists():
        return None
    found = {}
    fields = {"device", "serial", "owner", "ticket", "start", "end"}
    for row in _entries(path, fields, {"failure_domain", "stop_owner"} | LIMITS):
        name = row["device"]
        for key in LIMITS & row.keys():
            if type(row[key]) is not int or not 0 <= row[key] <= 500:
                raise ValueError(f"{path}: {key} must be a whole number from 0 to 500")
        if name in found:
            raise ValueError(f"{path}: repeated window for {name}")
        for key in ("start", "end"):
            value = row[key]
            if isinstance(value, str):
                value = datetime.fromisoformat(value)
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError(f"{path}: {key} requires a time and UTC offset")
            row[key] = value.astimezone(UTC)
        if row["start"] >= row["end"]:
            raise ValueError(f"{path}: start must be before end")
        found[name] = row
    return found


def exceptions(path):
    """Rule notes never remove or reclassify the actual configuration diff."""
    if not path.exists():
        return []
    found = []
    seen = set()
    fields = {"device", "serial", "rule", "owner", "ticket", "reason", "expires"}
    for row in _entries(path, fields):
        key = row["device"], identifier(row["rule"])
        if key in seen:
            raise ValueError(f"{path}: repeated exception for {key[0]} {key[1]}")
        seen.add(key)
        label(row["reason"], 240)
        if type(row["expires"]) is not date:
            raise ValueError(f"{path}: expires needs an unquoted YYYY-MM-DD")
        found.append(row)
    return found


if __name__ == "__main__":
    windows(Path("inventory/intent-windows.yml"))
    exceptions(Path("inventory/compliance-exceptions.yml"))
    firmware.rules()
