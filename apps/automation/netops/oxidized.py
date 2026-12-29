"""Connector between the device list and Oxidized (switch configuration archive).

Oxidized only fetches and stores; the encrypted archive stays written by `backup.save`.
Targets come exclusively from the device list NetBox writes. `store` fails closed: when the
hardware identity cannot be parsed from Oxidized's model comment header, or neither the model nor the hostname is
the one NetBox has, nothing is committed. With OBSERVED_REMOTE set it then publishes
the managed lines in plain text (netops.observed) for NetBox's config views, branch preview and config diff.
Oxidized fetches every switch hourly; with NETOPS_ARCHIVE_STATE set (a volume of the container) an unchanged fetch
makes no archive commit, except once a day a new receipt, without the configuration, so the proof of the switch's
identity stays current.
"""

import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from netops_inventory import changes
from netops_inventory.model import PLATFORMS, Device, Facts
from netops_inventory.onboard import slug

from . import Refused, backup, collectors, observed, sections
from .catalog import exact, same

MAX_BYTES = 16 * 1024 * 1024
BODY_START = re.compile(r"! Command: show running-config")
LAYOUT = 2  # one more whenever the copies say something else about the same switch, or hide more: then all are written anew
REARCHIVE = timedelta(hours=23)
# First line of a switch read through CloudVision (`netops cloudvision-config`); the rest is its configuration.
CLOUDVISION = "! CloudVision: "


def targets(devices: list[Device], by_cloudvision=lambda name, site: False) -> str:
    """Oxidized CSV source: name,ip,model,group (site). Switches only; nothing from discovery.

    `by_cloudvision(name, site)`: read this Arista switch through CloudVision, not SSH (onboard.read_from_cloudvision).
    """

    def model(d):
        through = d.platform == "eos" and by_cloudvision(d.name, d.site)
        return "eoscloudvision" if through else PLATFORMS[d.platform].oxidized

    rows = [
        f"{d.name},{d.address},{model(d)},{d.site}"
        for d in sorted(devices, key=lambda d: d.name)
        if collectors.switch(d)
    ]
    if not rows:
        raise ValueError("no switch targets in the approved inventory")
    return "\n".join(rows) + "\n"


def split(text: str) -> tuple[str, str]:
    """Separate Oxidized's leading model comments (header) from the device configuration."""
    if text.startswith(CLOUDVISION):
        header, _, body = text.partition("\n")
        return header, body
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
    if platform == "eos" and header.startswith(CLOUDVISION):
        return Facts(**json.loads(header.removeprefix(CLOUDVISION)))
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
        return Facts(pid, serial, field(r"^\s*(?:NXOS|system): +version +(\S+)", header))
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
        raise Refused(f"{device.name}: endpoint is not eligible for switch archives")
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise Refused(f"{device.name}: expected one bounded Oxidized output file")
    # Older switches keep an umlaut in one byte. Those bytes go into the archive as they are, else a restore would change them.
    raw = path.read_bytes()
    try:
        text, coding = raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, coding = raw.decode("latin-1"), "latin-1"
    header, body = split(text)
    facts = parse(device.platform, header, body)
    hostname = re.search(r"(?im)^(?:hostname|switchname)\s+\"?([^\s\"]+)", body)
    known = exact(library, device.platform, device.model)
    named = hostname and slug(hostname[1].split(".")[0]) == slug(device.name)
    if hostname and not named and not (known and same(known, device.platform, facts.model)):
        raise Refused(f"{device.name}: the switch at this address has another hostname")
    if not hostname or not sections.answered(body):
        raise Refused(f"{device.name}: running configuration missing, paged or rejected")
    revision = archive(device, body, facts, os.environ.get("NETOPS_ARCHIVE_STATE"), coding)
    if os.environ.get("OBSERVED_REMOTE"):
        state = os.environ.get("NETOPS_ARCHIVE_STATE")
        publish(device, body, facts, revision, state, path.stat().st_mtime)
    return revision


def publish(
    device: Device, body: str, facts: Facts, revision: str, state: str | None, read: float
) -> None:
    """The readable copies, once per archive commit, day and version of the standard and of the copies (LAYOUT): those are all they
    depend on.

    `read`: when Oxidized read the switch. Whoever changed it between the read before and this one is named with it.
    """
    standards = Path(os.environ.get("NETOPS_STANDARDS_DIR", "standards"))
    standard = standards / "platforms" / f"{device.platform}.yml"
    now = [
        LAYOUT,
        revision,
        datetime.now(UTC).date().isoformat(),
        sha256(standard.read_bytes()).hexdigest() if standard.is_file() else "",
        sha256(body.encode()).hexdigest(),
    ]
    marker = Path(state, f"{device.name}.observed") if state else None
    by = []
    if last := _noted(marker):
        if last == now:
            os.utime(marker, (read, read))
            return
        if len(last) == len(now) and last[-1] != now[-1]:
            by = changes.who(device.address, marker.stat().st_mtime, read)
    observed.save(device, sanitize(device, body), facts, revision, standards, by, read=read)
    if marker:
        _note(marker, now)
        os.utime(marker, (read, read))


def _noted(marker):
    """What was noted about a switch, or None: also when a full disk left half of it. It is then only archived once more."""
    try:
        return json.loads(marker.read_text(encoding="utf-8")) if marker else None
    except (FileNotFoundError, ValueError):
        return None


def _note(marker, what):
    """A full disk or a stop in between leaves the old note or the new one, never half."""
    new = marker.with_name(f"{marker.name}.new")  # not *.json: others list those
    new.write_text(json.dumps(what), encoding="utf-8")
    os.replace(new, marker)


def archive(device: Device, body: str, facts: Facts, state: str | None, coding: str = "utf-8") -> str:
    """One encrypted archive commit per change of the config, the switch's identity or its inventory entry (both
    are in the receipt), and a new receipt once a day. `state` remembers the last commit per switch; without it every
    fetch is archived."""
    receipt = [
        device.name,
        device.platform,
        device.address,
        device.model,
        facts.model,
        facts.serial,
        facts.version,
    ]
    digest = sha256(json.dumps([body, *receipt]).encode()).hexdigest()
    marker = Path(state, f"{device.name}.json") if state else None
    now, unchanged = datetime.now(UTC), False
    if last := _noted(marker):
        unchanged = last["digest"] == digest
        if unchanged and now - datetime.fromisoformat(last["archived"]) < REARCHIVE:
            return last["revision"]
    revision = backup.save(device, body.encode(coding), facts=facts, unchanged=unchanged)
    if marker:
        _note(marker, {"digest": digest, "revision": revision, "archived": now.isoformat()})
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
