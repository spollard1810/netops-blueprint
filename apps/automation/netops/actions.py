"""One port of one switch: show it, describe it, restart it, restart what it powers, test its cable (docs/actions.md).

A person starts these from NetBox, a flow in Node-RED through Semaphore. Nobody approves one, so the rules are here, where
neither can get around them. Like every writer gate (netops.change) this opens no session to a device: it names the target,
then judges the configuration the playbook read (automation/write/port.yml) and prints the exact lines.

Off and on again never depends on the job: the switch itself counts down and puts its configuration back (_send.yml), and
the port must have exactly its old configuration at the end.
"""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from connectors.netdisco import connector as netdisco
from netops_inventory import onboard

from . import Refused, change
from .netbox import NetBox

SETTINGS = "inventory/onboarding.yml"
FLOWS = "flows"  # the Semaphore account of Node-RED (automation/access.yml)
MARKS = ("CAM: ", "AP: ", "SW: ", "DEV: ")  # an automatic description starts with one of these
NOTE = "Port action"
HOURLY = 10  # automatic restarts of ports in an hour, over all switches: a flow gone wild stops here
PHYSICAL = re.compile(r"(?:[A-Za-z]*Ethernet|[A-Za-z]*GigE)\d+(?:/\d+)*")
MODE = re.compile(r"power inline (?:auto|static)\b.*")

SHOW = {
    "ios": (
        "show interfaces {}",
        "show interfaces {} counters errors",
        "show mac address-table interface {}",
        "show authentication sessions interface {} details",
        "show power inline {}",
        "show lldp neighbors {} detail",
    ),
    "eos": (
        "show interfaces {}",
        "show mac address-table interface {}",
        "show dot1x interface {} details",
        "show lldp neighbors {} detail",
    ),
}
CABLE = ("test cable-diagnostics tdr interface {}", "show cable-diagnostics tdr interface {}")


def lines_of(config, port):
    """The lines under `interface PORT`."""
    lines = [line.rstrip() for line in config.splitlines()]
    if f"interface {port}" not in lines:
        raise Refused(f"the switch has no port {port}; write it as the switch does")
    found = []
    for line in lines[lines.index(f"interface {port}") + 1 :]:
        if not line.startswith(" "):
            break
        found.append(line.strip())
    return found


def fingerprint(config):
    """The whole configuration without the lines that change by themselves."""
    moving = ("!", "Building configuration", "Current configuration", "ntp clock-period")
    kept = [line.rstrip() for line in config.splitlines() if not line.startswith(moving)]
    return sha256("\n".join(line for line in kept if line).encode()).hexdigest()


def _description(lines):
    return next((x.removeprefix("description ") for x in lines if x.startswith("description ")), "")


def refuse_important(device, port, lines):
    """Only a port somebody plugs a device into may go off, and only when it is known to be one."""
    if any(line.startswith("channel-group ") for line in lines):
        raise Refused(f"{port} belongs to a port-channel")
    if "no switchport" in lines or any(line.startswith("ip address ") for line in lines):
        raise Refused(f"{port} is a routed port")
    if "shutdown" in lines:
        raise Refused(f"{port} is shut down on purpose; somebody has to decide that")
    if port in device.transit_ports:
        raise Refused(f"{port} has a cable to another network device in NetBox")
    uplinks, known = netdisco.uplinks(device.address)
    if not known:
        raise Refused(
            "Netdisco has not read this switch lately, so nobody knows which ports lead to others"
        )
    if port in uplinks:
        raise Refused(f"{port} leads to another switch")


class Journal:
    """Who did what to a port, in its journal in NetBox. Also the memory for the limits: there is no other database."""

    def __init__(self, device, port):
        self.nb = NetBox(True)
        found = self.nb.one("dcim/devices", name=device.name)
        row = found and self.nb.one("dcim/interfaces", device_id=found["id"], name=port)
        if not row:
            raise Refused(f"NetBox has no port {port} on {device.name}")
        self.on = {"assigned_object_type": "dcim.interface", "assigned_object_id": row["id"]}

    def count(self, action, **where):
        """How often in the last hour."""
        since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        query = {"q": f"{NOTE}: {action}, automatic", "created_after": since, "limit": 1}
        return self.nb.api("GET", "extras/journal-entries", params=query | where)["count"]

    def write(self, text, kind="info"):
        self.nb.write(
            "POST", "extras/journal-entries", {**self.on, "kind": kind, "comments": f"{NOTE}: {text}"}
        )


def _restart(platform, action, lines):
    """(lines that turn it off, lines that bring it back, seconds between)"""
    if action == "bounce":
        return ["shutdown"], ["no shutdown"], 5
    if platform == "eos":
        return ["poe disabled"], ["no poe disabled"], 10
    back = next((line for line in lines if MODE.fullmatch(line)), "power inline auto")
    return ["power inline never"], [back], 10


def decide(device, action, port, raw, *, text="", by="", who="", before=None, settings=SETTINGS):
    """What the playbook does next, as Ansible vars. `by`: the Semaphore account; `who`: the person, for the journal.
    With `before` (a fingerprint) this is the check afterwards."""
    if raw is None:
        return {"target": change.target(device)}
    if action == "show":  # also on a switch that is changed elsewhere
        config = raw["config"]
    else:
        config = change.observed(device, raw)[1].decode()
    if not PHYSICAL.fullmatch(port):
        raise Refused(f"{port} is no port somebody plugs something into")
    lines, automatic = lines_of(config, port), by == FLOWS
    write = {"asset": device.name, "platform": device.platform, "action": action}
    if before:
        if action == "description":
            if _description(lines) != text:
                raise Refused("the switch did not take the description")
        elif fingerprint(config) != before:
            raise Refused(f"{port} is not configured as before")
        return {"status": f"{port}: {action} done", "write": write}
    if action == "show":
        return {"write": write | {"show": [line.format(port) for line in SHOW[device.platform]]}}
    if onboard.read_from_cloudvision(settings)(device.name, device.site):
        raise Refused("CloudVision manages this switch: change it there")
    if action == "cable":
        if automatic:
            raise Refused("a cable test can interrupt the link, so a person has to start it")
        if device.platform != "ios":
            raise Refused("a cable test from here works on Catalyst only")
        refuse_important(device, port, lines)
        Journal(device, port).write(f"cable test, by {who or by}")
        test, show = (line.format(port) for line in CABLE)
        return {"write": write | {"test": test, "show": [show]}}
    if action == "description":
        now = _description(lines)
        if automatic and now and not now.startswith(MARKS):
            if now not in onboard.placeholder_descriptions(settings):
                raise Refused(f"somebody wrote the description {now!r}, so it stays")
        if now == text:
            return {"converged": True, "write": write}
        send, more = [f"description {text}"], {}
        note = f"description {now!r} becomes {text!r}"
    else:
        if automatic and action == "poe":
            raise Refused("a person has to start this")
        refuse_important(device, port, lines)
        if action == "poe" and {"power inline never", "poe disabled"} & set(lines):
            raise Refused(f"the power of {port} is switched off on purpose")
        if action == "poe" and not netdisco.gives_power(device.address, port):
            raise Refused(f"{port} powers no device")
        send, back, hold = _restart(device.platform, action, lines)
        more = {"restore": back, "hold": hold}
        note = action
    journal = Journal(device, port)
    if automatic and action == "bounce":
        if journal.count(action, **journal.on):
            raise Refused(f"{port} was restarted less than an hour ago; a person can do it again")
        if journal.count(action) >= HOURLY:
            raise Refused(
                f"{HOURLY} ports were restarted in the last hour; something is wrong with the flow"
            )
        note = f"{action}, automatic"
    journal.write(f"{note}, by {who or by}")
    head = f"interface {port}"
    return {
        "converged": False,
        "write": write
        | more
        | {
            "changes": [{"parents": [head], "lines": send}],
            "commands": [head, *send],
            "verify": ["--before", fingerprint(config)],
        },
    }
