"""Plain-text current state of each switch: the observed-state repository (restricted read access).

`oxidized.store` calls `save` after every encrypted archive commit when OBSERVED_REMOTE is set. The encrypted
archive keeps the exact configuration (restores); this repository gets copies people and NetBox can read:

  configs/<device>.cfg    the whole running configuration with secrets stripped: Oxidized's own per-model secret
                          filters (deploy/compose/oxidized/sanitize.rb), then `leftover_secrets` refuses the publish
                          if anything still looks like a password hash, key or community. NetBox shows it (data
                          source "Observed state"); Gitea shows its history and the diff between any two versions.
                          Pull-request change review (`python -m tools.review`) reads the current value from it.
  standard/<device>.cfg   only the lines the configuration standard owns (standards/platforms/<platform>.yml), in
                          the standard's block order: netbox-config-diff compares it with the rendered standard.
  facts/<device>.yml      the switch that produced them (model, serial, firmware), the day it was read and the
                          archive commit it came from

One writer: the Oxidized hook, with its own deploy key.
"""

import os
import re
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory

import yaml

from . import backup

ATTEMPTS = 3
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


def blocks(text):
    """Top-level blocks of an IOS-style configuration: [first line, indented children...]. Comment lines (`!`)
    and `end` are dropped; a banner keeps its body up to its terminator (EOF, or the delimiter character)."""
    lines, out, index = text.splitlines(), [], 0
    while index < len(lines):
        line = lines[index].rstrip()
        index += 1
        if not line.strip() or line.startswith("!") or line == "end":
            continue
        if line[0].isspace() and out:
            out[-1].append(line)
            continue
        block = [line]
        end = _banner_end(line) if line.startswith("banner ") else None
        while end is not None and index < len(lines):
            body = lines[index].rstrip()
            index += 1
            block.append(body)
            if (body.strip() == "EOF") if end == "EOF" else (end in body):
                break
        out.append(block)
    return out


def _banner_end(line):
    """What ends a banner that starts on `line`: EOF (EOS), its delimiter (IOS, e.g. ^C), or None if it is
    complete on this line."""
    parts = line.split(maxsplit=2)
    if len(parts) == 2:
        return "EOF"
    rest = parts[2]
    delimiter = "^C" if rest.startswith("^C") else rest[0]
    return None if delimiter in rest[len(delimiter) :] else delimiter


def standard_scope(text, standard):
    """The lines the standard owns, grouped in the standard's block order (`order`, `blocks.<name>.owns`), with
    the `ignore` patterns removed from each line."""
    owned = {name: [] for name in standard["order"]}
    for block in blocks(text):
        for name in standard["order"]:
            if re.match(standard["blocks"][name]["owns"], block[0]):
                owned[name].extend(block)
                break
    lines = [line for name in standard["order"] for line in owned[name]]
    for pattern in standard.get("ignore", []):
        lines = [re.sub(pattern, "", line).rstrip() for line in lines]
    return "".join(line + "\n" for line in lines if line.strip())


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


def _commit(remote, device, content):
    with TemporaryDirectory() as directory:

        def git(*args):
            return (
                backup.archive_git(directory, *args, key_variable="OBSERVED_KEY_FILE").decode().strip()
            )

        git("clone", "--depth=1", "--branch", "main", "--no-checkout", "--", remote, ".")
        git("read-tree", "HEAD")
        before = git("write-tree")
        # This device's files that the current layout no longer produces (e.g. a retired directory) go away.
        stale = [
            p for p in git("ls-files", "--", f"*/{device.name}.*").splitlines() if p not in content
        ]
        if stale:
            git("rm", "--cached", "-q", "--", *stale)
        scratch = Path(directory, ".netops-blob")
        for path, text in content.items():
            scratch.write_text(text, encoding="utf-8")
            blob = git("hash-object", "-w", "--no-filters", scratch.name)
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
        if git("write-tree") == before:
            return git("rev-parse", "HEAD")
        git(
            "-c",
            "user.name=NetOps Observed",
            "-c",
            "user.email=netops@localhost",
            "commit",
            "-m",
            f"Observed {device.name}",
        )
        git("push", "origin", "HEAD:refs/heads/main")
        return git("rev-parse", "HEAD")


def save(device, sanitized, facts, archive, standards=None):
    """Commit one fetched configuration's readable copies; returns the observed-state commit."""
    standards = Path(standards or os.environ.get("NETOPS_STANDARDS_DIR", "standards"))
    content = files(device, sanitized, facts, archive, standards)
    remote = backup.archive_remote("OBSERVED_REMOTE")
    # Oxidized fetches several switches at once; a push that lost the race to another device retries on top of it.
    for _ in range(ATTEMPTS - 1):
        with suppress(CalledProcessError):
            return _commit(remote, device, content)
    return _commit(remote, device, content)
