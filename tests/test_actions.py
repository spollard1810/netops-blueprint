"""Port actions: what netops.actions refuses, what it sends, and that a restarted port is exactly as before."""

import os
import tempfile
import unittest
from argparse import ArgumentParser, Namespace
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from lab.devices.ios.emulator import Shell, Switch
from netops import Refused, actions
from netops.commands import actions as command
from netops_inventory.model import inventory

DEVICES = {d.name: d for d in inventory(Path("examples/inventory.yml"))}
ACCESS, LEAF = DEVICES["access-01"], DEVICES["leaf-01"]
PORT = "GigabitEthernet1/0/1"
CONFIG = """hostname access-01
!
archive
 path flash:netops-archive
!
interface GigabitEthernet1/0/1
 description CAM
 switchport access vlan 40
 switchport mode access
 power inline static max 15400
 spanning-tree portfast
!
interface GigabitEthernet1/0/2
 description door controller, ask Ana
!
interface GigabitEthernet1/0/3
 switchport mode trunk
 channel-group 1 mode active
!
interface GigabitEthernet1/0/4
 shutdown
!
interface GigabitEthernet1/0/5
 power inline never
!
interface GigabitEthernet1/0/6
!
interface Vlan10
 ip address 192.0.2.1 255.255.255.0
!
end
"""
EOS = """hostname leaf-01
interface Ethernet2
   description CAM
   switchport access vlan 10
interface Ethernet3
end
"""
INFO = {
    "ios": "Cisco IOS XE Software, Version 17.12.4\nModel Number : C9300-24T\nSystem Serial Number : LAB1000",
    "eos": "Arista DCS-7050SX3-48YC8-F\nSerial number: LAB1004\nSoftware image version: 4.32.2F",
}


class Memory:
    """NetBox's journal."""

    def __init__(self):
        self.said, self.counts = [], {}

    def unconfirmed(self):
        return False

    def __call__(self, device, port):
        self.on = {"assigned_object_id": port}
        return self

    def count(self, action, **where):
        return self.counts.get("port" if where else "all", 0)

    def write(self, text, kind="info"):
        self.said.append(text)


class Notes:
    """NetBox as far as the real Journal asks it: one port and its journal entries, newest first."""

    def __init__(self):
        self.entries = []

    def __call__(self, apply):
        return self

    def one(self, path, **query):
        return {"id": 7}

    def api(self, method, path, params):
        since = params.get("created_after", "")
        rows = [
            row
            for row in reversed(self.entries)
            if params.get("q", "") in row["comments"]
            and row["created"] > since
            and row["id"] == params.get("id", row["id"])
            and row["author"] == params.get("created_by", row["author"])
        ]
        return {"count": len(rows), "results": rows[: params["limit"]]}

    def write(self, method, path, body):
        self.entries.append(
            {
                "id": len(self.entries) + 1,
                "author": "netops-journal",
                "comments": body["comments"],
                "kind": {"value": body["kind"]},
                "created": datetime.now(UTC).isoformat(),
            }
        )

    def two_hours_pass(self):
        for row in self.entries:
            then = datetime.fromisoformat(row["created"]) - timedelta(hours=2)
            row["created"] = then.isoformat()


class Case(unittest.TestCase):
    def setUp(self):
        self.journal = Memory()
        self.settings = Path(self.enterContext(tempfile.TemporaryDirectory()), "onboarding.yml")
        self.settings.write_text(
            "management_networks: [192.0.2.0/24]\nport_actions:\n"
            "  access-01: [bounce, poe, cable]\n  leaf-01: [bounce, poe, cable]\n"
        )
        self.accounts = self.settings.with_name("access.yml")
        self.accounts.write_text(
            "people:\n  ana: {operator: ana, privileged: ana-adm}\n  ben: {operator: ben}\n"
            "services: {netbox: [read, write], flows: [act], events: [write]}\n"
        )
        self.enterContext(patch.dict("os.environ", NETOPS_PEOPLE="ana-adm,cy-adm"))
        for target, value in (
            ("netops.actions.Journal", self.journal),
            ("netops.actions.netdisco.uplinks", lambda address: ({"GigabitEthernet1/0/6"}, True)),
            ("netops.actions.netdisco.gives_power", lambda address, port: port == PORT),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def decide(self, action, port=PORT, config=CONFIG, device=ACCESS, **more):
        raw = {"info": INFO[device.platform], "config": config}
        files = {"settings": self.settings, "accounts": self.accounts}
        return actions.decide(device, action, port, raw, **files, **({"by": "ana-adm"} | more))

    def refused(self, reason, *args, **more):
        with self.assertRaisesRegex(Refused, reason):
            self.decide(*args, **more)


class Rules(Case):
    def test_switch_login_is_not_an_action_grant(self):
        for rule in (
            "",
            "port_actions: {leaf-01: [bounce]}",
            "port_actions: {access-01: [description]}",
        ):
            self.settings.write_text("management_networks: [192.0.2.0/24]\n" + rule)
            with self.subTest(rule=rule), self.assertRaisesRegex(Refused, "not enabled"):
                actions.decide(ACCESS, "bounce", PORT, None, by="ana-adm", settings=self.settings)
            self.refused("not enabled", "bounce", by="flows")
            self.assertIn("show", self.decide("show")["write"])
        self.assertFalse(self.journal.said)

    def test_no_action_writes_a_description(self):
        """It belongs to NetBox. Settings of an older version may still list it."""
        self.settings.write_text(
            "management_networks: [192.0.2.0/24]\nport_actions: {access-01: [description, bounce]}"
        )
        self.assertEqual(self.decide("bounce")["write"]["commands"][-1], "shutdown")
        parser = ArgumentParser()
        command.register(lambda name, **_: parser)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["--action=description", f"--port={PORT}"])

    def test_ports_that_must_not_go_off(self):
        for port, reason in {
            "GigabitEthernet1/0/3": "port-channel",
            "GigabitEthernet1/0/4": "on purpose",
            "GigabitEthernet1/0/6": "another switch",
            "GigabitEthernet9/9/9": "has no port",
            "Vlan10": "plugs something",
            "GigabitEthernet1/0/1-5": "no port somebody",
            "GigabitEthernet1/0/1,GigabitEthernet1/0/2": "no port somebody",
            "range GigabitEthernet1/0/1": "no port somebody",
        }.items():
            for action in ("bounce", "poe", "cable"):
                with self.subTest(port=port, action=action):
                    self.refused(reason, action, port)
        self.assertEqual(self.journal.said, [])
        cabled = replace(ACCESS, transit_ports=[PORT])
        self.refused("a cable to another network device", "bounce", device=cabled)
        with patch("netops.actions.netdisco.uplinks", return_value=(set(), False)):
            self.refused("not read this switch lately", "bounce")

    def test_the_switch_must_be_able_to_undo_it(self):
        """A restart counts on the switch putting the port back when the job loses it."""
        for old, new, reason in (
            ("archive\n path flash:netops-archive\n", "", "no configuration archive"),
            ("path flash:", "path tftp://192.0.2.9/", "archive is on a server"),
        ):
            with self.subTest(reason):
                self.refused(reason, "bounce", config=CONFIG.replace(old, new))
        self.assertEqual(self.journal.said, [])

    def test_a_banner_is_no_port(self):
        text = f"banner login ^C\ninterface {PORT}\n shutdown\n^C\n"
        self.assertEqual(actions.lines_of(text + CONFIG, PORT), actions.lines_of(CONFIG, PORT))

    def test_untrusted_actor_and_unsafe_input_never_reach_a_change(self):
        for name in ("", " ", " flows", "flows\n"):
            self.refused("Semaphore account", "bounce", by=name, who="admin")
        self.refused("a person", "poe", by="Flows", who="admin")
        for line in (
            "switchport mode trunk",
            "switchport trunk allowed vlan 10",
            "switchport mode dynamic auto",
            "ipv6 address 2001:db8::1/64",
        ):
            self.refused(
                "trunk|routed", "bounce", config=CONFIG.replace("switchport mode access", line)
            )
        self.refused("access port", "bounce", "GigabitEthernet1/0/2", by="flows")
        self.assertEqual(self.journal.said, [])
        self.decide("bounce", by="flows", who="admin")
        self.assertIn("by flows", self.journal.said[-1])

    def test_half_a_configuration_does_not_hide_a_trunk(self):
        half = CONFIG[: CONFIG.index(" switchport mode access")]
        self.assertIn(f"interface {PORT}\n", half)
        self.refused("broke off", "bounce", config=half)

    def test_power(self):
        self.refused("on purpose", "poe", "GigabitEthernet1/0/5")
        self.refused("powers no device", "poe", "GigabitEthernet1/0/2")
        plain = CONFIG.replace(" power inline static max 15400\n", "")
        self.assertEqual(self.decide("poe", config=plain)["write"]["restore"], ["power inline auto"])

    def test_what_a_flow_may_do(self):
        flow = {"by": "flows"}
        self.refused("a person", "poe", **flow)
        self.refused("a person", "cable", **flow)
        self.assertEqual(self.decide("bounce", **flow)["write"]["commands"][-1], "shutdown")
        self.assertIn("bounce, automatic", self.journal.said[-1])
        self.journal.counts = {"port": 1}
        self.refused("less than an hour", "bounce", **flow)
        self.assertIn("restore", self.decide("bounce")["write"], "a person may do it again")
        self.journal.counts = {"all": actions.HOURLY}
        self.refused("wrong with the flow", "bounce", **flow)

    def test_only_a_listed_person_is_a_person(self):
        """A service account somebody adds later gets the rules for automatic use without being named anywhere."""
        for account in ("ana-adm", "netbox"):
            with self.subTest(account):
                self.decide("poe", by=account)
                self.assertNotIn("automatic", self.journal.said[-1])
        for account in ("flows", "events", "ana", "ben", "none", "somebody", "Ana-ADM", "Netbox"):
            with self.subTest(account):
                self.refused(
                    f"a person has to start this, and {account} is nobody's", "poe", by=account
                )
                self.refused("a person", "cable", by=account)
                self.decide("bounce", by=account)
                self.assertIn("bounce, automatic", self.journal.said[-1])
        self.refused("a person", "poe", by="cy-adm")  # no longer listed
        # Listed, but without an account when access was set up last: whoever has the name now can be anybody.
        for known in ("", "cy-adm"):
            with patch.dict("os.environ", NETOPS_PEOPLE=known):
                self.refused("a person", "poe")
        with patch.dict("os.environ"):
            del os.environ["NETOPS_PEOPLE"]
            self.refused("a person", "poe")
        self.accounts.write_text("")
        self.refused("a person", "poe")

    def test_a_switch_changed_elsewhere_is_only_shown(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Path(folder, "onboarding.yml")
            settings.write_text(
                "management_networks: [192.0.2.0/24]\nread_from_cloudvision: [leaf-01]\nport_actions: {leaf-01: [bounce]}\n"
            )
            raw = {"info": INFO["eos"], "config": EOS}
            with self.assertRaisesRegex(Refused, "CloudVision"):
                actions.decide(LEAF, "bounce", "Ethernet2", raw, by="ana-adm", settings=settings)
            shown = actions.decide(LEAF, "show", "Ethernet2", raw, settings=settings)
        self.assertIn("show interfaces Ethernet2", shown["write"]["show"])


class Outcomes(Case):
    def setUp(self):
        journal = actions.Journal  # the real one: what it writes and reads back is under test here
        super().setUp()
        self.notes = Notes()
        self.seen = self.enterContext(patch("netops.actions.netdisco.seen_after", return_value=True))
        for target, value in (
            ("netops.actions.Journal", journal),
            ("netops.actions.NetBox", self.notes),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def outcome(self, action, **how):
        args = Namespace(
            action=action, port=PORT, by="ana-adm", who="", **({"done": False, "failed": False} | how)
        )
        command.run(args, DEVICES, ACCESS)

    def flow_restarts(self):
        return self.decide("bounce", by="flows")

    def test_a_flow_restarts_again_only_after_a_restart_that_worked(self):
        self.flow_restarts()
        self.outcome("bounce", done=True)
        self.notes.two_hours_pass()
        self.flow_restarts()  # and this job dies: no outcome is ever noted
        self.notes.two_hours_pass()
        self.refused("a person has to look", "bounce", by="flows")
        self.decide("bounce")
        self.outcome("bounce", done=True)
        self.notes.two_hours_pass()
        self.flow_restarts()
        self.outcome("bounce", failed=True)
        self.notes.two_hours_pass()
        self.refused("a person has to look", "bounce", by="flows")

    def test_success_requires_the_writer_and_later_forwarding_evidence(self):
        self.flow_restarts()
        self.outcome("bounce", done=True)
        self.notes.two_hours_pass()
        self.seen.return_value = False
        self.refused("a person has to look", "bounce", by="flows")
        self.seen.return_value = True
        self.notes.entries[-1]["author"] = "other"
        self.refused("a person has to look", "bounce", by="flows")
        self.notes.entries[-1].update(
            author="netops-journal", comments="description: Port action: bounce worked, by test"
        )
        self.refused("a person has to look", "bounce", by="flows")

    def test_a_failed_power_restart_stops_a_flow_until_a_restart_works(self):
        self.decide("poe")
        self.outcome("poe", failed=True)
        self.refused("a person has to look", "bounce", by="flows")
        # a cable test that works says nothing about the restart
        self.decide("cable")
        self.outcome("cable", done=True)
        self.refused("a person has to look", "bounce", by="flows")
        self.decide("bounce")
        self.outcome("bounce", done=True)
        self.assertIn("restore", self.flow_restarts()["write"])


class AsBefore(Case):
    def session(self, lines):
        for line in lines:
            said = self.shell.run(line)
            self.assertNotIn("%", said or "", line)

    def config(self):
        return self.shell.run("show running-config")

    def test_a_restarted_port_has_its_old_configuration(self):
        for action, off in (("bounce", " shutdown"), ("poe", " power inline never")):
            with self.subTest(action):
                self.shell = Shell(Switch(CONFIG))
                before = self.config()
                write = self.decide(action, config=before)["write"]
                self.session(["configure terminal", *write["commands"]])
                self.assertIn(off, self.shell.run("do show running-config").splitlines())
                self.session([*write["restore"], "end"])
                check = {"before": write["verify"][1]}
                other = ["interface GigabitEthernet1/0/2", "description somebody works here"]
                self.session(["configure terminal", *other, "end"])
                self.assertIn("done", self.decide(action, config=self.config(), **check)["status"])
                self.session(["configure terminal", f"interface {PORT}", "description other", "end"])
                self.refused("not configured as before", action, config=self.config(), **check)


if __name__ == "__main__":
    unittest.main()
