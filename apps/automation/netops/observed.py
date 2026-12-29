"""Plain-text current state of each switch: the observed-state repository (restricted read access).

`oxidized.store` calls `save` after every encrypted archive commit when OBSERVED_REMOTE is set. The encrypted
archive keeps the exact configuration (restores); this repository gets copies people and NetBox can read:

  configs/<device>.cfg    the whole running configuration with secrets stripped: Oxidized's own per-model secret
                          filters (deploy/compose/oxidized/sanitize.rb), then `leftover_secrets` refuses the publish
                          if anything still looks like a password hash, key or community. NetBox shows it (data
                          source "Observed state"); Gitea shows its history and the diff between any two versions.
                          Branch preview, the baseline of a switch and what was changed on it by hand come from it.
  standard/<device>.cfg   only the lines the configuration standard owns (standards/platforms/<platform>.yml,
                          netops.sections), in the standard's block order: netbox-config-diff compares it with the
                          rendered standard.
  facts/<device>.yml      the switch that produced them (model, serial, firmware), the day it was read, the archive
                          commit it came from, when Oxidized read this configuration (NetBox compares that with the
                          last push) and, right after a change, who made it

Who changed a switch, as far as it says so by syslog (netops_inventory.changes), is the author of the commit: Gitea's
history and blame show that name beside each line.

One writer: the Oxidized hook, with its own deploy key.
"""

import io
import os
import re
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import yaml

from netops_inventory import contexts
from netops_inventory.source import endpoint, request

from . import Refused, backup, sections

# Safety net after sanitizing: a value that still looks like a secret stops the publish for that device. The filters
# themselves are in deploy/compose/oxidized/sanitize.rb; sanitize_check.py beside them tries both when the image is built.
_KIND = r"(?:[ \t]+(?:\d|8a|sha512|ciphertext)(?=[ \t]))?+"  # how it is scrambled
# `password encryption aes` is a setting.
_NO_SECRET = r"(?![ \t]+(?:encryption|encryption-key|policy|minimum|prompt|required|strength-check|hidden>)(?![\w-]))"
_VALUE = r'[ \t]+(?!"?<)\S'
LEFTOVER = re.compile(
    r"\$(?:1c?|2[aby]?|5|6|8|9|14|y|sha512)\$[^\s<]"  # crypt hashes
    rf"|(?<![\w-])(?:(?:(?:server|shared|pre-shared)-)?key|key-octet-string|passphrase|password|secret)(?:[ \t]+[0-9a-f]+(?=[ \t]+(?:\d|8a)[ \t]))?+[ \t]+(?:\d|8a)(?![ \t]+(?:key-string|encrypted-key)[ \t]){_VALUE}"
    rf"|\b(?:key-string|authentication text|nhrp authentication|(?:(?:ospf|rip)(?: \d+(?:\.\d+){{3}})?|virtual-link .*) authentication-key|(?:area|domain)-password){_KIND}{_VALUE}"
    rf"|\bipsec[ \t]+spi[ \t]+\d+{_VALUE}|\b(?:authentication|message-digest)-key[ \t]+\d+[ \t]+[a-z][\w-]*{_KIND}{_VALUE}"  # NTP, OSPF
    rf"|^[ \t]*(?:(?:radius|tacacs)-server\b.*\bkey|(?:ip|mpls|isis)\b.*\bpassword){_KIND}{_VALUE}"
    rf"|^enable (?:password|secret)(?:[ \t]+level[ \t]+\d+)?+{_KIND}{_VALUE}"
    rf"|^[ \t]*snmp-server (?:community|host\b.*\bversion[ \t]+(?:1|2c)){_VALUE}"
    r'|\bauth[ \t]+(?:md5|sha\S*)[ \t]+(?!"?<|auth-pass)\S'
    r'|\bpriv[ \t]+(?:3?des|aes\S*)(?:[ \t]+\d{3}(?=[ \t]))?+[ \t]+(?!"?<|priv-pass)\S'
    r"|^[ \t]+authentication-key[ \t]+\d[ \t]+(?!<)\S"  # NX-OS, below a virtual link
    r"|-(?:cv|ingest)auth=key,(?!<)"
    rf"|\b(?:server-private\b.*\bkey|authentication mode hmac-sha\S*|cts sxp default password|test username \S+ password|encrypted-key){_KIND}{_VALUE}"
    rf"|\bciphertext{_VALUE}"
    r"|\b[a-z]+://[^\s:/@]+:(?!<)[^\s@]+@"
    r'|<secret hidden>"?[ \t]+"?[A-Za-z0-9+/=]{24}'
    rf"|(?<![\w<-])(?:password|passphrase|secret){_NO_SECRET}{_KIND}{_VALUE}"  # as somebody typed it, or in a command
    rf"|\b(?:server-key|isakmp key|pac key|run-opts(?:[ \t]+\d+)?){_KIND}{_VALUE}"
    r"|\b(?:key|password|secret|ciphertext|auth-pass|priv-pass)[ \t]+[A-Za-z0-9+/=]{24}",  # long ones
    re.I,
)


def leftover_secrets(text):
    """Line numbers (1-based) that still hold something that looks like a secret. What people write, as a description, is
    not looked at, nor is a banner, nor the number of an NTP key."""
    return [
        number
        for number, line in enumerate(sections.without_banners(text).split("\n"), 1)
        if LEFTOVER.search(line)
        and not sections.FREE_TEXT.match(line)
        and not sections.KEY_NUMBER.match(line)
    ]


def standard_scope(text, standard):
    """The lines the standard owns, in the standard's block order (netops.sections.owned). Not the ports and VLANs a push sends:
    those are the switch's own, and what differs there is on NetOps > Changed on switches."""
    names = [name for name in standard["order"] if name not in standard.get("push", [])]
    return sections.text(sections.owned(text, standard, names))


def files(device, sanitized, facts, archive, standards, by=(), read=None):
    """{repository path: content} for one device. `sanitized` is the whole configuration with secrets stripped, `read` when it
    was read (seconds since 1970)."""
    leftovers = leftover_secrets(sanitized)
    if leftovers:
        raise Refused(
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
    if read is not None:
        about["read"] = datetime.fromtimestamp(read, UTC).isoformat(timespec="seconds")
    if by:
        about["changed_by"] = list(by)
    content = {
        f"configs/{device.name}.cfg": sanitized.rstrip("\n") + "\n",
        f"facts/{device.name}.yml": yaml.safe_dump(about, sort_keys=False),
    }
    standard = Path(standards) / "platforms" / f"{device.platform}.yml"
    if standard.is_file():
        scope = contexts.load(standard)[0]["standard"]
        content[f"standard/{device.name}.cfg"] = standard_scope(sanitized, scope)
    return content


def save(device, sanitized, facts, archive, standards, by=(), read=None):
    """Commit one fetched configuration's readable copies; returns the observed-state commit."""
    content = files(device, sanitized, facts, archive, standards, by, read)
    return publish(backup.archive_remote("OBSERVED_REMOTE"), device, content, by)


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


def publish(remote, device, content, by=()):
    return backup.commit(
        remote,
        {path: text.encode() for path, text in content.items()},
        f"Observed {device.name}" + (f", changed by {', '.join(by)}" if by else ""),
        drop=[f"*/{device.name}.*"],  # files of a retired layout go away
        author=", ".join(by) or "NetOps Observed",
        key_variable="OBSERVED_KEY_FILE",
    )
