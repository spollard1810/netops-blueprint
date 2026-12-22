"""Connector between Git-reviewed inventory and Oxidized (switch configuration archive).

Oxidized only fetches and stores; the encrypted archive stays written by `backup.save`.
Targets come exclusively from the reviewed inventory file. `store` fails closed: when the
hardware identity cannot be parsed from Oxidized's model comment header, or does not match the
inventory's approved catalog model, nothing is committed. With OBSERVED_REMOTE set it then publishes
the managed lines in plain text (netops.observed) for NetBox's config views, branch preview and config diff.
"""

import os
import re
import subprocess
from pathlib import Path

from netops_inventory.model import PLATFORMS, Device, Facts

from . import backup, collectors, observed
from .catalog import definition

MAX_BYTES = 16 * 1024 * 1024
BODY_START = re.compile(r"! Command: show running-config")


def targets(devices: list[Device]) -> str:
    """Oxidized CSV source: name,ip,model,group (site). Switches only; nothing from discovery."""
    rows = [
        f"{d.name},{d.address},{PLATFORMS[d.platform].oxidized},{d.site}"
        for d in sorted(devices, key=lambda d: d.name)
        if collectors.switch(d)
    ]
    if not rows:
        raise ValueError("no switch targets in the approved inventory")
    return "\n".join(rows) + "\n"


def split(text: str) -> tuple[str, str]:
    """Separate Oxidized's leading model comments (header) from the device configuration."""
    lines = text.splitlines(keepends=True)
    end = len(lines)
    for index, line in enumerate(lines):
        comment = not line.strip() or line.strip() == "!" or line.startswith("! ")
        if not comment or BODY_START.match(line):
            end = index
            break
    header = "".join(re.sub(r"^! ?", "", line) for line in lines[:end])
    return header, "".join(lines[end:])


def parse(platform: str, header: str, body: str) -> Facts:
    """Model, serial and firmware from the Oxidized header. Ambiguity raises (collectors.field)."""
    field = collectors.field
    if platform == "ios":
        entry = r'^NAME: *"[^"]*", *DESCR: *"[^"]*"\s*\nPID: *([^,\s]+)\s*,[^\n]*SN: *(\S+)'
        chassis = re.search(entry, header, re.M)
        if not chassis:
            raise ValueError("unrecognized or ambiguous device response")
        version = (
            r"^Cisco IOS XE Software, Version +([^,\s]+)"
            if re.search(r"^Cisco IOS XE Software, Version", header, re.M)
            else r"^Cisco IOS Software, (?:[^\n]*?\b)?Version +([^,\s]+)"
        )
        return Facts(chassis[1], chassis[2], field(version, header))
    if platform == "nxos":
        pid, serial = field(r'^NAME: *"?Chassis"?,[^\n]*\nPID: *([^,\s]+)[^\n]*SN: *(\S+)', header)
        return Facts(pid, serial, field(r"^\s*NXOS: version +(\S+)", header))
    if platform == "eos":
        return Facts(
            field(r"^\s*Model +Description\s*\n\s*-+ +-+\s*\n\s*(\S+)", header),
            column(header, r"HW Version +Serial Number", 1),
            field(r"^! device: [^\n(]*\([^,\n]+, EOS-(\d+(?:\.\d+)+[A-Z]?)", body),
        )
    if platform == "aoscx":
        product = field(r"^\s*Product Name\s*:\s*(.+)$", header)
        return Facts(
            field(r"\b(J[A-Z0-9]{5}|R[0-9A-Z]{5}|S[0-9A-Z]{5})\b", product),
            field(r"^\s*Chassis Serial (?:Nbr|Number)\s*:\s*(\S+)", header),
            field(r"^\s*ArubaOS-CX Version\s*:\s*(\S+)", header),
        )
    if platform == "aos":
        return Facts(
            field(r"\b(J[A-Z0-9]{5})\b", header),
            field(r"Serial Number\s*:\s*(\S+)", header),
            field(r"Software revision\s*:\s*(\S+)", header),
        )
    raise ValueError("unsupported switch OS")


def column(text: str, heading: str, index: int) -> str:
    """Value under the `index`-th dashed column of a table whose header matches `heading`.

    EOS `show inventory` leaves HW Version empty on virtual switches, so split by the dash ruler's
    column positions instead of by whitespace. Exactly one table and a non-empty cell are required.
    """
    tables = re.findall(rf"^[ \t]*{heading}[^\n]*\n([ \t]*-[- \t]*)\r?\n([^\r\n]*)", text, re.M)
    if len(tables) != 1:
        raise ValueError("unrecognized or ambiguous device response")
    ruler, row = tables[0]
    spans = [m.span() for m in re.finditer(r"-+", ruler)]
    if index >= len(spans):
        raise ValueError("unrecognized or ambiguous device response")
    start, end = spans[index]
    value = row[start : end + 1].strip()
    if not value or " " in value:
        raise ValueError("unrecognized or ambiguous device response")
    return value


def store(device: Device, path: Path, library: Path) -> str:
    """Archive one Oxidized output file through the single encrypted-archive writer."""
    if not collectors.switch(device):
        raise ValueError("endpoint is not eligible for switch archives")
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("expected one bounded Oxidized output file")
    text = path.read_bytes().decode("utf-8")
    header, body = split(text)
    facts = parse(device.platform, header, body)
    definition(library, device, facts)
    if not re.search(r"(?im)^hostname\s+\S+", body) or re.search(
        r"(?im)^(?:%|invalid input|access denied)|--more--", body
    ):
        raise ValueError("running configuration missing, paged or rejected")
    revision = backup.save(device, body.encode(), facts=facts)
    if os.environ.get("OBSERVED_REMOTE"):
        observed.save(device, sanitize(device, body), facts, revision)
    return revision


def sanitize(device: Device, config: str) -> str:
    """The configuration with secrets stripped by Oxidized's own model filters (oxidized-sanitize, in the image)."""
    return subprocess.run(
        ["oxidized-sanitize", PLATFORMS[device.platform].oxidized],
        input=config.encode(),
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout.decode("utf-8")
