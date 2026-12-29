"""One port of one switch: show it, restart it, restart what it powers, test its cable (docs/actions.md).

A person starts these from NetBox, a flow in Node-RED through Semaphore. Nobody approves one, so the rules are here, where
neither can get around them. Like every writer gate (netops.change) this opens no session to a device: it names the target,
then judges the configuration the playbook read (automation/write/port.yml) and prints the exact lines.

Off and on again never depends on the job: the switch itself counts down and puts its configuration back (_send.yml), and
the port must have exactly its old lines at the end.

The journal gets a note before a change and another with its outcome. A flow does not restart a port whose last restart
has no good outcome: it did not work, or the job died, and repeating it blindly is not safe.
"""

import os
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from connectors.netdisco import connector as netdisco
from netops_inventory import onboard
from netops_inventory.model import load

from . import Refused, change, sections
from .netbox import NetBox

SETTINGS = "inventory/onboarding.yml"
ACCOUNTS = "automation/access.yml"
FORMS = "netbox"  # NetBox's Semaphore account: only a signed-in person with the right to do so starts anything through it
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
    found = [block for block in sections.blocks(config) if block[0] == f"interface {port}"]
    if not found:
        raise Refused(f"the switch has no port {port}; write it as the switch does")
    return [line.strip() for line in found[0][1:]]


def fingerprint(lines):
    """What a port has under its name. The rest of the switch is not the port's business: somebody may be at work there."""
    return sha256("\n".join(lines).encode()).hexdigest()


def refuse_important(device, port, lines):
    """Only a port somebody plugs a device into may go off, and only when it is known to be one."""
    if any(line.startswith("channel-group ") for line in lines):
        raise Refused(f"{port} belongs to a port-channel")
    if "no switchport" in lines or any(
        line.startswith(("ip address ", "ipv6 address ", "ip unnumbered ")) for line in lines
    ):
        raise Refused(f"{port} is a routed port")
    if any(
        line.startswith(("switchport trunk ", "switchport mode ")) and line != "switchport mode access"
        for line in lines
    ):
        raise Refused(f"{port} is a trunk or not in access mode")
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
        self.address, self.port = device.address, port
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

    def unconfirmed(self):
        """Whether the last restart of this port, or of its power, did not work or never said that it did."""
        newest = []
        for action in ("bounce", "poe"):
            query = {"q": f"{NOTE}: {action}", "ordering": "-created,-id", "limit": 1} | self.on
            page = self.nb.api("GET", "extras/journal-entries", params=query)
            if page["count"] and not page["results"]:
                return True
            if page["results"]:
                newest.append(page["results"][0])
        if not newest:
            return False
        last = max(newest, key=lambda row: (row["created"], row["id"]))
        if last["kind"]["value"] != "success" or not last["comments"].startswith(
            (f"{NOTE}: bounce worked, by ", f"{NOTE}: poe worked, by ")
        ):
            return True
        trusted = self.nb.api(
            "GET",
            "extras/journal-entries",
            params=self.on | {"id": last["id"], "created_by": "netops-journal", "limit": 1},
        )
        return trusted["count"] != 1 or not netdisco.seen_after(
            self.address, self.port, last["created"]
        )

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


def actor(by, who):
    if not by or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}", by):
        raise Refused("missing or invalid Semaphore account")
    return f"{by} (task message: {who!r})" if who else by


def person(account, accounts=ACCOUNTS):
    """Whether somebody is behind a Semaphore account. Every other one, also one nobody listed, gets the rules for automatic use.
    Semaphore lets every local account change its own name, so a listed one counts only if it had its account when `sh setup.sh
    access` ran last (NETOPS_PEOPLE, gitops/semaphore/main.tf): then nobody else can take it. Capital letters count too."""
    people = (load(Path(accounts)) or {}).get("people") or {}
    accounts = {roles["privileged"] for roles in people.values() if roles.get("privileged")}
    return account in {FORMS} | (accounts & set(os.environ.get("NETOPS_PEOPLE", "").split(",")))


def decide(
    device, action, port, raw, *, by="", who="", before=None, settings=SETTINGS, accounts=ACCOUNTS
):
    """What the playbook does next, as Ansible vars. `by`: the Semaphore account; `who`: the person, for the journal.
    With `before` (a fingerprint) this is the check afterwards."""
    if action != "show":
        started = actor(by, who)
        if action not in onboard.port_actions(settings, device.name):
            raise Refused(f"{action} is not enabled for {device.name} in port_actions")
    if raw is None:
        return {"target": change.target(device)}
    if action == "show":  # also on a switch that is changed elsewhere
        config = raw["config"]
    else:
        config = change.observed(device, raw)[1].decode()
    if not PHYSICAL.fullmatch(port):
        raise Refused(f"{port} is no port somebody plugs something into")
    lines = lines_of(config, port)
    write = {"asset": device.name, "platform": device.platform, "action": action}
    if before:
        if fingerprint(lines) != before:
            raise Refused(f"{port} is not configured as before")
        return {"status": f"{port}: {action} done", "write": write}
    if action == "show":
        return {"write": write | {"show": [line.format(port) for line in SHOW[device.platform]]}}
    if onboard.read_from_cloudvision(settings)(device.name, device.site):
        raise Refused("CloudVision manages this switch: change it there")
    automatic = not person(by, accounts)
    if automatic and action != "bounce":
        raise Refused(
            f"a person has to start this, and {by} is nobody's privileged account in {ACCOUNTS} (capital letters count), "
            "or got its account in Semaphore after sh setup.sh access ran last"
        )
    if action == "cable":
        if device.platform != "ios":
            raise Refused("a cable test from here works on Catalyst only")
        refuse_important(device, port, lines)
        Journal(device, port).write(f"cable test, by {started}")
        test, show = (line.format(port) for line in CABLE)
        return {"write": write | {"test": test, "show": [show]}}
    refuse_important(device, port, lines)
    if automatic and not any(
        line == "switchport mode access" or line.startswith("switchport access vlan ") for line in lines
    ):
        raise Refused(f"{port} is not known to be an access port")
    if action == "poe" and {"power inline never", "poe disabled"} & set(lines):
        raise Refused(f"the power of {port} is switched off on purpose")
    if action == "poe" and not netdisco.gives_power(device.address, port):
        raise Refused(f"{port} powers no device")
    try:
        sections.refuse_without_undo(device.platform, config)
    except ValueError as why:
        raise Refused(str(why)) from None
    send, back, hold = _restart(device.platform, action, lines)
    note = action
    journal = Journal(device, port)
    if automatic:
        if journal.unconfirmed():
            raise Refused(
                f"no verified restart and later Netdisco sighting for {port}; a person has to look"
            )
        if journal.count(action, **journal.on):
            raise Refused(f"{port} was restarted less than an hour ago; a person can do it again")
        if journal.count(action) >= HOURLY:
            raise Refused(
                f"{HOURLY} ports were restarted in the last hour; something is wrong with the flow"
            )
        note = f"{action}, automatic"
    journal.write(f"{note}, by {started}")
    head = f"interface {port}"
    return {
        "write": write
        | {
            "restore": back,
            "hold": hold,
            "changes": [{"parents": [head], "lines": send}],
            "commands": [head, *send],
            "verify": ["--before", fingerprint(lines)],
        },
    }
