"""Review gates for device writes. The device is only ever touched by automation/write/*.yml.

Every writer command runs twice per job, both read-only on the device:
`--emit-vars` names the one eligible target, then `--emit-vars --observed FILE` validates the state the
playbook captured and prints the exact intent as Ansible vars. Nothing here opens a device session.
"""

import json
import re
import sys
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from netops_inventory.model import load

from . import collectors

# ansible_network_os per platform; the collection must be pinned in automation/collections.yml.
NETWORK_OS = {
    "ios": "cisco.ios.ios",
    "nxos": "cisco.nxos.nxos",
    "eos": "arista.eos.eos",
    "aoscx": "arubanetworks.aoscx.aoscx",
    "aos": "arubanetworks.aos_switch.arubaoss",
}
SWITCH_ROLES = {"access", "core", "distribution", "leaf", "spine", "router"}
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
    return facts, text.encode()


def plan(device, path):
    change = load(path)
    if (
        set(change) != {"ticket", "device", "interface", "serial", "before", "after"}
        or change["device"] != device.name
    ):
        raise ValueError("expected a single device change")
    if not re.fullmatch("CHG-[0-9]+", change["ticket"]) or not re.fullmatch(
        r"[a-zA-Z0-9-]{1,64}", change["serial"]
    ):
        raise ValueError("invalid change or serial")
    if (
        device.platform not in PORTS
        or change["interface"] in device.transit_ports
        or not re.fullmatch(PORTS[device.platform], change["interface"])
    ):
        raise ValueError("unsupported platform or interface")
    for key in ["before", "after"]:
        if (
            not re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,62})?", change[key])
            or change[key].strip() != change[key]
        ):
            raise ValueError("unsafe description")
    if change["before"] == change["after"]:
        raise ValueError("same before and after")
    return {"target": asdict(device), "change": change}


def digest(document):
    return sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def authorize(document, approval):
    if approval != digest(document):
        raise ValueError("reviewed plan hash required")


def current(config, interface):
    """The single description of one interface block inside a full running configuration."""
    text = config.decode() if isinstance(config, bytes) else config
    blocks = re.findall(
        r"(?im)^interface[ \t]+" + re.escape(interface) + r"[ \t]*\r?\n((?:[ \t]+[^\n]*(?:\n|$))*)",
        text,
    )
    if len(blocks) != 1:
        raise ValueError("interface not found")
    lines = re.findall(r"(?im)^[ \t]+description[ \t]+(.+?)[ \t]*\r?$", blocks[0])
    if len(lines) > 1:
        raise ValueError("ambiguous interface state")
    return lines[0] if lines else ""


def description(device, document, raw, approval=None, *, verify=False, recheck=None):
    """Gate one description change; return Ansible vars. With an approval also archive the old config."""
    if approval:
        authorize(document, approval)
    if raw is None:
        return {"target": target(device)}
    change = document["change"]
    port = change["interface"]
    facts, config = observed(device, raw)
    if facts.serial != change["serial"]:
        raise ValueError("hardware identity changed")
    actual = current(config, port)
    if verify:
        if actual != change["after"]:
            raise RuntimeError("verification failed; reconcile state before rollback")
        return {"status": "verified running config", "ticket": change["ticket"]}
    if actual not in (change["before"], change["after"]):
        raise ValueError("unexpected current description")
    converged = actual == change["after"]
    revision = None
    if approval and not converged:
        if recheck:
            recheck(facts, config)
        from . import backup

        revision = backup.save(device, config, facts=facts)
    return {
        "sha256": digest(document),
        "plan": document,
        "converged": converged,
        "config_sha256": sha256(config).hexdigest(),
        "backup": revision,
        "write": {
            "asset": device.name,
            "ticket": change["ticket"],
            "platform": device.platform,
            "interface": port,
            "before": change["before"],
            "description": change["after"],
            "parents": ["interface " + port],
            "lines": ["description " + change["after"] if change["after"] else "no description"],
        },
    }
