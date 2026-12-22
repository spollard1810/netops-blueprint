"""Plain-text current state of the lines NetOps manages on one switch: the observed-state repository.

`oxidized.store` calls `save` after every encrypted archive commit when OBSERVED_REMOTE is set. Only managed lines
leave the archive: hostname, NTP, DNS and syslog servers, LLDP, VLAN IDs, and the description and access VLAN of
every endpoint interface (transit, trunk and aggregate ports excluded). They are rendered with
intent/templates/switch.j2, the template NetBox renders the intended state with, so both compare line by line
(netbox-config-diff in NetBox, `python -m tools.review` in pull requests). Passwords, keys, communities, ACLs and
every other line stay encrypted in the archive. A line this parser does not recognize is left out, never guessed.

Repository layout (one writer: the Oxidized hook, with its own deploy key):
  configs/<device>.cfg   managed lines
  facts/<device>.yml     the switch that produced them, the day it was read and the archive commit it came from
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


def files(device, config, facts, archive, root):
    """{repository path: content} for one device."""
    text = config.decode("utf-8") if isinstance(config, bytes) else config
    about = {
        "device": device.name,
        "platform": device.platform,
        "model": device.model,
        "serial": facts.serial,
        "firmware": facts.version,
        "checked": datetime.now(UTC).date().isoformat(),
        "archive": archive,
    }
    return {
        f"configs/{device.name}.cfg": render(device, managed(device, text), root),
        f"facts/{device.name}.yml": yaml.safe_dump(about, sort_keys=False),
    }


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


def save(device, config, facts, archive, root=None):
    """Commit the managed lines of one fetched configuration; returns the observed-state commit."""
    root = Path(root or os.environ.get("NETOPS_INTENT_DIR", "intent"))
    content = files(device, config, facts, archive, root)
    remote = backup.archive_remote("OBSERVED_REMOTE")
    # Oxidized fetches several switches at once; a push that lost the race to another device retries on top of it.
    for _ in range(ATTEMPTS - 1):
        with suppress(CalledProcessError):
            return _commit(remote, device, content)
    return _commit(remote, device, content)
