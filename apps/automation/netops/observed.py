"""Plain-text current state of each switch: the observed-state repository (restricted read access).

`oxidized.store` calls `save` after every encrypted archive commit when OBSERVED_REMOTE is set. The encrypted
archive keeps the exact configuration (restores); this repository gets copies people and NetBox can read:

  configs/<device>.cfg    the whole running configuration with secrets stripped: Oxidized's own per-model secret
                          filters (deploy/compose/oxidized/sanitize.rb), then `leftover_secrets` refuses the publish
                          if anything still looks like a password hash, key or community. NetBox shows it (data
                          source "Observed state"); Gitea shows its history and the diff between any two versions.
  standard/<device>.cfg   only the lines the configuration standard owns (standards/platforms/<platform>.yml), in
                          the standard's block order: netbox-config-diff compares it with the rendered standard.
  managed/<device>.cfg    the lines change files manage (hostname, NTP, DNS, syslog, LLDP, VLAN IDs, endpoint port
                          description and access VLAN), rendered with intent/templates/switch.j2: change review in
                          pull requests (`python -m tools.review`). A line this parser does not recognize is left out.
  facts/<device>.yml      the switch that produced them (model, serial, firmware), the day it was read and the
                          archive commit it came from

One writer: the Oxidized hook, with its own deploy key.
"""

import os
import re
from contextlib import suppress
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import yaml
from hier_config import get_hconfig

from . import backup, intent
from .intent_parse import DRIVERS, _vlans

AGGREGATE = re.compile(
    r"(?:switchport (?:mode )?trunk|vlan trunk|channel-group |lag |lacp |port-channel )"
)
ACCESS_VLAN = re.compile(r"(?:switchport access vlan|vlan access|untagged vlan) (\d+)")
LLDP = {"lldp run": True, "no lldp run": False, "feature lldp": True, "no feature lldp": False}
SERVERS = {
    "ntp": r"ntp server ([0-9.]+)(?: prefer)?",
    "dns": r"ip (?:name-server|dns server-address(?: priority \d+)?) ([0-9. ]+)",
    "logging": r"logging (?:(?:server|host) )?([0-9.]+)",
}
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


def _addresses(rows, pattern):
    """Global IPv4 servers in rows that are nothing but `pattern`; VRF-, source- or name-qualified rows are skipped."""
    found = []
    for row in rows:
        match = re.fullmatch(pattern, row)
        if not match:
            continue
        try:
            found.extend(str(IPv4Address(word)) for word in match[1].split())
        except ValueError:
            continue
    return list(dict.fromkeys(found))


def managed(device, text):
    """The managed values of one running configuration, in intent's shape (netops_intent)."""
    if device.platform not in DRIVERS or device.platform not in intent.ENDPOINT_PORTS:
        raise ValueError("no observed-state parser for this platform")
    tree = get_hconfig(DRIVERS[device.platform], text)
    rows = [line.text for line in tree]
    hosts = [row[9:].strip('"') for row in rows if row.startswith("hostname ")]
    if len(hosts) != 1:
        raise ValueError("unrecognized configuration")
    values = {"hostname": hosts[0]}
    for key, pattern in SERVERS.items():
        if servers := _addresses(rows, pattern):
            values[key] = servers
    lldp = [LLDP[row] for row in rows if row in LLDP]
    if len(lldp) == 1:
        values["lldp"] = lldp[0]
    if vlans := _vlans(rows):
        values["vlans"] = vlans
    prefix = "name " if device.platform == "aos" else "description "
    ports = {}
    for block in tree:
        if not block.text.startswith("interface "):
            continue
        port, lines = block.text[10:], [child.text for child in block]
        if (
            port in device.transit_ports
            or not re.fullmatch(intent.ENDPOINT_PORTS[device.platform], port)
            or any(AGGREGATE.match(line) for line in lines)
        ):
            continue
        entry = {}
        descriptions = [line[len(prefix) :].strip('"') for line in lines if line.startswith(prefix)]
        if descriptions:
            entry["description"] = descriptions[0]
        access = [int(m[1]) for line in lines if (m := ACCESS_VLAN.fullmatch(line))]
        if access:
            entry["access_vlan"] = access[0]
        # A bare endpoint port is published too: "no description" is state a change review compares against.
        ports[port] = entry
    if ports:
        values["interfaces"] = ports
    return values


def render(device, values, root):
    source = (Path(root) / "templates" / "switch.j2").read_text(encoding="utf-8").strip()
    obj = SimpleNamespace(name=device.name, platform=SimpleNamespace(slug=device.platform))
    return intent.template(source).render(device=obj, netops_intent=values).strip() + "\n"


def files(device, config, sanitized, facts, archive, root, standards):
    """{repository path: content} for one device. `sanitized` is the whole configuration with secrets stripped."""
    text = config.decode("utf-8") if isinstance(config, bytes) else config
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
        f"managed/{device.name}.cfg": render(device, managed(device, text), root),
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


def save(device, config, sanitized, facts, archive, root=None, standards=None):
    """Commit one fetched configuration's readable copies; returns the observed-state commit."""
    root = Path(root or os.environ.get("NETOPS_INTENT_DIR", "intent"))
    standards = Path(standards or os.environ.get("NETOPS_STANDARDS_DIR", "standards"))
    content = files(device, config, sanitized, facts, archive, root, standards)
    remote = backup.archive_remote("OBSERVED_REMOTE")
    # Oxidized fetches several switches at once; a push that lost the race to another device retries on top of it.
    for _ in range(ATTEMPTS - 1):
        with suppress(CalledProcessError):
            return _commit(remote, device, content)
    return _commit(remote, device, content)
