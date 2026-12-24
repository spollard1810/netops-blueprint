"""Plain-text current state of each switch: the observed-state repository (restricted read access).

`oxidized.store` calls `save` after every encrypted archive commit when OBSERVED_REMOTE is set. The encrypted
archive keeps the exact configuration (restores); this repository gets copies people and NetBox can read:

  configs/<device>.cfg    the whole running configuration with secrets stripped: Oxidized's own per-model secret
                          filters (deploy/compose/oxidized/sanitize.rb), then `leftover_secrets` refuses the publish
                          if anything still looks like a password hash, key or community. NetBox shows it (data
                          source "Observed state"); Gitea shows its history and the diff between any two versions.
                          Branch preview and the intent baseline (automation/intent-baseline.sh) read it.
  standard/<device>.cfg   only the lines the configuration standard owns (standards/platforms/<platform>.yml,
                          netops.sections), in the standard's block order: netbox-config-diff compares it with the
                          rendered standard.
  facts/<device>.yml      the switch that produced them (model, serial, firmware), the day it was read and the
                          archive commit it came from

One writer: the Oxidized hook, with its own deploy key.
"""

import io
import os
import re
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import yaml

from netops_inventory.source import endpoint, request

from . import backup, sections

# Safety net after sanitizing: a value that still looks like a secret stops the publish for that device.
LEFTOVER = re.compile(
    r"\$(?:1|2[aby]?|5|6|8|9|y|sha512)\$[^\s<]+"  # crypt hashes
    r"|\b(?:key|password|secret|key-string|server-key|pre-shared-key)\s+[07]\s+(?!<)\S+"  # clear text, type 7
    r"|^\s*snmp-server community\s+(?!<)\S+"
    r"|\b(?:key|password|secret|ciphertext|auth-pass|priv-pass)\s+(?!<)[A-Za-z0-9+/=]{24,}",  # long blobs
    re.I | re.M,
)


def leftover_secrets(text):
    """Line numbers (1-based) that still hold something that looks like a secret."""
    return sorted({text.count("\n", 0, m.start()) + 1 for m in LEFTOVER.finditer(text)})


def standard_scope(text, standard):
    """The lines the standard owns, in the standard's block order (netops.sections.owned)."""
    return sections.text(sections.owned(text, standard))


def files(device, sanitized, facts, archive, standards):
    """{repository path: content} for one device. `sanitized` is the whole configuration with secrets stripped."""
    leftovers = leftover_secrets(sanitized)
    if leftovers:
        raise ValueError(
            f"{device.name}: lines {leftovers} still look like secrets after sanitizing; nothing published"
        )
    about = {
        "device": device.name,
        "platform": device.platform,
        "model": facts.model,
        "serial": facts.serial,
        "firmware": facts.version,
        "checked": datetime.now(UTC).date().isoformat(),
        "archive": archive,
    }
    content = {
        f"configs/{device.name}.cfg": sanitized.rstrip("\n") + "\n",
        f"facts/{device.name}.yml": yaml.safe_dump(about, sort_keys=False),
    }
    standard = Path(standards) / "platforms" / f"{device.platform}.yml"
    if standard.is_file():
        scope = yaml.safe_load(standard.read_text(encoding="utf-8"))["standard"]
        content[f"standard/{device.name}.cfg"] = standard_scope(sanitized, scope)
    return content


def save(device, sanitized, facts, archive, standards):
    """Commit one fetched configuration's readable copies; returns the observed-state commit."""
    content = files(device, sanitized, facts, archive, standards)
    return publish(backup.archive_remote("OBSERVED_REMOTE"), device, content)


def read():
    """{"configs": {device: text}, "facts": {device: values}} as published last (OBSERVED_URL, OBSERVED_TOKEN)."""
    url = endpoint("OBSERVED_URL") + "/api/v1/repos/network/observed-state/archive/main.tar.gz"
    answer = request("GET", url, headers={"Authorization": "token " + os.environ["OBSERVED_TOKEN"]})
    result = {"configs": {}, "facts": {}}
    with tarfile.open(fileobj=io.BytesIO(answer.content)) as archive:
        for member in archive:
            kind, _, name = member.name.partition("/")[2].partition("/")
            if kind in result and member.isfile():
                text = archive.extractfile(member).read().decode("utf-8")
                result[kind][Path(name).stem] = yaml.safe_load(text) if kind == "facts" else text
    return result


def publish(remote, device, content):
    return backup.commit(
        remote,
        {path: text.encode() for path, text in content.items()},
        f"Observed {device.name}",
        drop=[f"*/{device.name}.*"],  # files of a retired layout go away
        author="NetOps Observed",
        key_variable="OBSERVED_KEY_FILE",
    )
