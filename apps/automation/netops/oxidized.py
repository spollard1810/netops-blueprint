"""Connector between Git-reviewed inventory and Oxidized (switch configuration archive).

Oxidized only fetches and stores; the encrypted archive stays written by `backup.save`.
Targets come exclusively from the reviewed inventory file. `store` fails closed: when the
hardware identity cannot be parsed from Oxidized's model comment header, or does not match the
inventory's approved catalog model, nothing is committed.
"""

import re
from pathlib import Path

from netops_inventory.model import Device, Facts

from . import backup, collectors
from .catalog import definition

# Inventory platform -> Oxidized model. Oxidized prefixes every model comment line with "! ".
MODELS = {"ios": "ios", "nxos": "nxos", "eos": "eos", "aoscx": "aoscx", "aos": "procurve"}
MAX_BYTES = 16 * 1024 * 1024
BODY_START = re.compile(r"! Command: show running-config")


def targets(devices: list[Device]) -> str:
    """Oxidized CSV source: name,ip,model,group (site). Switches only; nothing from discovery."""
    rows = [
        f"{d.name},{d.address},{MODELS[d.platform]},{d.site}"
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
            field(r"^\s*HW Version +Serial Number[^\n]*\n\s*-+ [^\n]*\n\s*\S+\s+(\S+)", header),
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
    return backup.save(device, body.encode(), facts=facts)
