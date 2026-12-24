"""Shared review gate for device writes (netops.intent, provision identity, bootstrap). The device is only ever touched
by automation/write/*.yml.

Every writer command runs twice per job, both read-only on the device:
`--emit-vars` names the one eligible target, then `--emit-vars --observed FILE` validates the state the
playbook captured and prints the exact intent as Ansible vars. Nothing here opens a device session.
"""

import json
import re
import sys
from hashlib import sha256
from pathlib import Path

from netops_inventory import onboard
from netops_inventory.model import PLATFORMS, SWITCH_ROLES

from . import Refused, collectors
from .sections import CLOUDVISION, cloudvision

# ansible_network_os per platform (netops_inventory.model.PLATFORMS); collections pinned in automation/collections.yml.
NETWORK_OS = {name: p.network_os for name, p in PLATFORMS.items() if p.network_os}
PORTS = {
    "ios": r"GigabitEthernet\d+/\d+/\d+",
    "nxos": r"Ethernet\d+/\d+",
    "eos": r"Ethernet\d+(?:/\d+)?",
    "aoscx": r"\d+/\d+/\d+",
}


def writer_arguments(command):
    command.add_argument(
        "--emit-vars", action="store_true", help="print Ansible vars for automation/write"
    )
    command.add_argument("--observed", metavar="FILE", help="JSON device observations; - reads stdin")
    command.add_argument(
        "--verify", action="store_true", help="require the observed state to be converged"
    )


def observations(args):
    """Return the playbook's captured device state, or None for the target-only first pass."""
    if not args.emit_vars:
        raise ValueError("device writes run through automation/write; add --emit-vars")
    if not args.observed:
        if args.verify:
            raise ValueError("verification needs the observed device state")
        return None
    raw = (
        json.load(sys.stdin)
        if args.observed == "-"
        else json.loads(Path(args.observed).read_text("utf-8"))
    )
    if not isinstance(raw, dict) or not all(isinstance(v, dict) for v in raw.values()):
        raise ValueError("expected device name to observation mapping")
    return raw


def target(device, *, config=True):
    """The only management endpoint a playbook may log in to, and the read-only commands to capture."""
    if device.platform not in NETWORK_OS or device.role not in SWITCH_ROLES:
        raise ValueError("endpoint is not eligible for switch access")
    show = {
        "info": "show system" if device.platform in ("aos", "aoscx") else "show version",
        "hardware": {"aos": "show modules", "nxos": "show inventory"}.get(device.platform),
        "config": "show running-config" if config else None,
    }
    return {
        "name": device.name,
        "address": device.address,
        "platform": device.platform,
        "network_os": NETWORK_OS[device.platform],
        "observe": show,
    }


def exception(device):
    """The approved exception for a switch CloudVision manages; jobs run in a checkout of main."""
    return onboard.cloudvision_exception("inventory/onboarding.yml", device.name)


def observed(device, raw, *, config=True):
    """Parse one captured observation like a live read: facts plus the full running config."""
    if (
        not isinstance(raw, dict)
        or raw.keys() - {"info", "hardware", "config"}
        or not isinstance(raw.get("info"), str)
    ):
        raise ValueError("incomplete device observation")
    facts = collectors.switch_facts(device.platform, raw["info"], raw.get("hardware") or "")
    if not config:
        return facts, None
    text = raw.get("config")
    if (
        not isinstance(text, str)
        or not re.search(r"(?im)^hostname\s+\S+", text)
        or re.search(r"(?im)^(?:%|invalid input|access denied)|--more--", text)
    ):
        raise ValueError("running configuration missing, paged or rejected")
    if cloudvision(device.platform, text) and not exception(device):
        raise Refused(CLOUDVISION)
    return facts, text.encode()


def digest(document):
    return sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def authorize(document, approval):
    if approval != digest(document):
        raise ValueError("reviewed plan hash required")
