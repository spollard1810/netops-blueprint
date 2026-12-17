"""Only interface descriptions may be changed. No general snippet executor."""

import json
import re
from dataclasses import asdict
from hashlib import sha256

from netops_inventory.model import load

from . import collectors

PORTS = {
    "ios": r"GigabitEthernet\d+/\d+/\d+",
    "nxos": r"Ethernet\d+/\d+",
    "eos": r"Ethernet\d+(?:/\d+)?",
    "aoscx": r"\d+/\d+/\d+",
}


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


def current(session, interface):
    text = session.send_command("show running-config interface " + interface)
    if not re.search(r"(?im)^interface\s+" + re.escape(interface) + r"[ \t]*$", text):
        raise ValueError("interface not found")
    lines = re.findall(r"(?im)^[ \t]+description[ \t]+(.+)$", text)
    if len(lines) > 1:
        raise ValueError("ambiguous interface state")
    return lines[0].strip() if lines else ""


def apply_change(device, document, approval, *, recheck=None):
    from . import backup

    authorize(document, approval)
    change = document["change"]
    port = change["interface"]
    with collectors.connect(device) as session:
        facts, config = collectors.read_switch(session, device, True)
        if facts.serial != change["serial"]:
            raise ValueError("hardware identity changed")
        actual = current(session, port)
        if actual == change["after"]:
            return {"status": "already converged"}
        if actual != change["before"]:
            raise ValueError("unexpected current description")
        if recheck:
            recheck(facts, config)
        revision = backup.save(device, config, facts=facts)
        if recheck:
            recheck(*collectors.read_switch(session, device, True))
        if current(session, port) != actual:
            raise ValueError("interface changed during backup")
        command = "description " + change["after"] if change["after"] else "no description"
        session.send_config_set(
            ["interface " + port, command],
            error_pattern=r"(?im)^(?:%|error:|invalid input|permission denied)",
        )
        if current(session, port) != change["after"]:
            raise RuntimeError("verification failed; reconcile state before rollback")
        return {"status": "verified running config", "backup": revision, "ticket": change["ticket"]}
