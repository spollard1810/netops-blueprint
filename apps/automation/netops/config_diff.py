"""Compare two exact archived snapshots without checking out or logging configuration."""

import difflib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

import pyrage
from defusedxml import ElementTree as safe_xml

from netops_inventory.model import Facts

from .backup import archive_git, archive_remote, recipients


def _lines(platform, data):
    text = data.decode("utf-8").replace("\r\n", "\n")
    if not text.strip():
        raise ValueError("empty snapshot")
    if platform == "ion":
        text = json.dumps(json.loads(text), indent=2, sort_keys=True)
    elif platform == "panos":
        root = safe_xml.fromstring(text)
        if root.tag != "config":
            raise ValueError("expected PAN-OS config")
        ElementTree.indent(root)
        text = ElementTree.tostring(root, encoding="unicode")
    return text.splitlines(keepends=True)


def _snapshots(device, *revisions, evidence=False):
    for rev in revisions:
        if not re.fullmatch("[0-9a-f]{40}", rev):
            raise ValueError("supply full archive commit IDs")
    identity = Path(os.environ["AGE_IDENTITY_FILE"]).read_text(encoding="utf-8")
    keys = [
        pyrage.x25519.Identity.from_str(line.strip())
        for line in identity.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    with TemporaryDirectory() as directory:
        git = partial(archive_git, directory)
        git("init", "--bare")
        git("fetch", "--no-tags", "--depth=1", "--", archive_remote(), *dict.fromkeys(revisions))

        def snapshot(rev):
            blob = git("cat-file", "blob", f"{rev}:{device.name}.age")
            raw = pyrage.decrypt(blob, keys)
            if not evidence:
                return _lines(device.platform, raw)
            data = git("cat-file", "blob", f"{rev}:{device.name}.receipt.age")
            receipt = json.loads(pyrage.decrypt(data, keys))
            if receipt["digest"] != sha256(raw).hexdigest() or any(
                receipt[k] != getattr(device, k) for k in ("name", "platform", "address", "model")
            ):
                raise ValueError("snapshot scope mismatch")
            return receipt, raw

        return {rev: snapshot(rev) for rev in dict.fromkeys(revisions)}


def latest_facts(device, max_age=timedelta(hours=48)):
    """Model, serial and firmware from the newest archive receipt of `device` (written by the Oxidized hook after
    it proved the switch's identity). Refuses a receipt older than `max_age` or from before receipts named the
    hardware model."""
    with TemporaryDirectory() as directory:
        git = partial(archive_git, directory)
        git("init", "--bare")
        git("fetch", "--no-tags", "--depth=1", "--", archive_remote(), "main")
        head = git("rev-parse", "FETCH_HEAD").decode().strip()
    receipt, _ = _snapshots(device, head, evidence=True)[head]
    captured = datetime.fromisoformat(receipt["captured"])
    if "hardware" not in receipt or datetime.now(UTC) - captured > max_age:
        raise ValueError(f"{device.name}: no current archive receipt; wait for Oxidized's next fetch")
    return Facts(receipt["hardware"], receipt["serial"], receipt["firmware"])


def compliance(device, policy, observed):
    if set(policy) != {"device", "baseline", "approved"} or policy["device"] != device.name:
        raise ValueError("expected device-specific baseline policy")
    baseline = policy["baseline"]
    approved = policy["approved"]
    if not isinstance(approved, dict) or len(approved) > 10 or baseline in approved:
        raise ValueError("invalid approved revisions")
    if any(not re.fullmatch(r"CHG-[0-9]+", ticket) for ticket in approved.values()):
        raise ValueError("expected approved change tickets")
    contents = _snapshots(device, baseline, observed, *approved)
    matches = [ticket for rev, ticket in approved.items() if contents[observed] == contents[rev]]
    status = (
        "baseline" if contents[observed] == contents[baseline] else "approved" if matches else "drift"
    )
    return {"device": device.name, "observed": observed, "status": status, "matching_tickets": matches}


def compare(device, before, after, output=None):
    snapshots = _snapshots(device, before, after)
    left, right = snapshots[before], snapshots[after]
    result = {
        "device": device.name,
        "before": before,
        "after": after,
        "changed": left != right,
        "added": 0,
        "removed": 0,
        "hunks": 0,
    }
    if left == right:
        return result
    patch = []
    for index, line in enumerate(difflib.unified_diff(left, right, before, after)):
        if index >= 2:
            if line.startswith("@@"):
                result["hunks"] += 1
            elif line.startswith("+"):
                result["added"] += 1
            elif line.startswith("-"):
                result["removed"] += 1
        if output:
            patch.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    if output:
        if output.suffix != ".age":
            raise ValueError("encrypted diff must end in .age")
        encrypted = pyrage.encrypt("".join(patch).encode(), recipients())
        with output.open("xb") as stream:
            stream.write(encrypted)
    return result
