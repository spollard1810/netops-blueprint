"""Compare two exact archived snapshots without checking out or logging configuration."""

import difflib
import json
import os
import re
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

import pyrage
from defusedxml import ElementTree as safe_xml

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


def compare(device, before, after, output=None):
    for rev in (before, after):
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
        git("fetch", "--no-tags", "--depth=1", "--", archive_remote(), before, after)

        def snapshot(rev):
            blob = git("cat-file", "blob", f"{rev}:{device.name}.age")
            return _lines(device.platform, pyrage.decrypt(blob, keys))

        left, right = snapshot(before), snapshot(after)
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
