"""Port actions: what netops.actions refuses, what it sends, and that a restarted port is exactly as before."""

import json
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest.mock import patch

from lab.devices.ios.emulator import Shell, Switch
from netops import Refused, actions
from netops_inventory.model import inventory

DEVICES = {d.name: d for d in inventory(Path("examples/inventory.yml"))}
ACCESS, LEAF = DEVICES["access-01"], DEVICES["leaf-01"]
SETTINGS = Path("examples/onboarding.yml")
PORT = "GigabitEthernet1/0/1"
CONFIG = """hostname access-01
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
"""
INFO = {
    "ios": "Cisco IOS XE Software, Version 17.12.4\nModel Number : C9300-24T\nSystem Serial Number : LAB1000",
    "eos": "Arista DCS-7050SX3-48YC8-F\nSerial number: LAB1004\nSoftware image version: 4.32.2F",
}


class Memory:
    """NetBox's journal."""

    def __init__(self):
        self.said, self.counts = [], {}

    def __call__(self, device, port):
        self.on = {"assigned_object_id": port}
        return self

    def count(self, action, **where):
        return self.counts.get("port" if where else "all", 0)

    def write(self, text, kind="info"):
        self.said.append(text)


class Case(unittest.TestCase):
    def setUp(self):
        self.journal = Memory()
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
        return actions.decide(
            device, action, port, raw, settings=SETTINGS, **({"by": "ana-adm"} | more)
        )

    def refused(self, reason, *args, **more):
        with self.assertRaisesRegex(Refused, reason):
            self.decide(*args, **more)


class Rules(Case):
    def test_ports_that_must_not_go_off(self):
        for port, reason in {
            "GigabitEthernet1/0/3": "port-channel",
            "GigabitEthernet1/0/4": "on purpose",
            "GigabitEthernet1/0/6": "another switch",
            "GigabitEthernet9/9/9": "has no port",
            "Vlan10": "plugs something",
        }.items():
            for action in ("bounce", "poe", "cable"):
                with self.subTest(port=port, action=action):
                    self.refused(reason, action, port)
        self.assertEqual(self.journal.said, [])
        with patch("netops.actions.netdisco.uplinks", return_value=(set(), False)):
            self.refused("not read this switch lately", "bounce")

    def test_power(self):
        self.refused("on purpose", "poe", "GigabitEthernet1/0/5")
        self.refused("powers no device", "poe", "GigabitEthernet1/0/2")
        plain = CONFIG.replace(" power inline static max 15400\n", "")
        self.assertEqual(self.decide("poe", config=plain)["write"]["restore"], ["power inline auto"])

    def test_what_a_flow_may_do(self):
        flow = {"by": actions.FLOWS}
        self.refused("a person", "poe", **flow)
        self.refused("a person", "cable", **flow)
        self.assertEqual(self.decide("bounce", **flow)["write"]["commands"][-1], "shutdown")
        self.assertIn("bounce, automatic", self.journal.said[-1])
        self.journal.counts = {"port": 1}
        self.refused("less than an hour", "bounce", **flow)
        self.assertFalse(self.decide("bounce")["converged"], "a person may do it again")
        self.journal.counts = {"all": actions.HOURLY}
        self.refused("wrong with the flow", "bounce", **flow)

    def test_a_flow_replaces_only_descriptions_nobody_wrote(self):
        flow = {"by": actions.FLOWS, "text": "CAM: lobby east"}
        self.assertEqual(
            self.decide("description", **flow)["write"]["commands"],
            [f"interface {PORT}", "description CAM: lobby east"],
        )
        self.assertFalse(self.decide("description", "GigabitEthernet1/0/6", **flow)["converged"])
        moved = CONFIG.replace("description CAM\n", "description DEV: printer\n")
        self.assertFalse(self.decide("description", config=moved, **flow)["converged"])
        same = CONFIG.replace("description CAM\n", "description CAM: lobby east\n")
        self.assertTrue(self.decide("description", config=same, **flow)["converged"])
        self.refused("somebody wrote", "description", "GigabitEthernet1/0/2", **flow)
        self.assertFalse(self.decide("description", "GigabitEthernet1/0/2", text="x")["converged"])

    def test_a_switch_changed_elsewhere_is_only_shown(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Path(folder, "onboarding.yml")
            settings.write_text(
                "management_networks: [192.0.2.0/24]\nread_from_cloudvision: [leaf-01]\n"
            )
            raw = {"info": INFO["eos"], "config": EOS}
            with self.assertRaisesRegex(Refused, "CloudVision"):
                actions.decide(LEAF, "bounce", "Ethernet2", raw, by="ana-adm", settings=settings)
            shown = actions.decide(LEAF, "show", "Ethernet2", raw, settings=settings)
        self.assertIn("show interfaces Ethernet2", shown["write"]["show"])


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
                self.assertIn("done", self.decide(action, config=self.config(), **check)["status"])
                self.session(["configure terminal", f"interface {PORT}", "description other", "end"])
                self.refused("not configured as before", action, config=self.config(), **check)

    def test_the_description_is_read_back(self):
        after = CONFIG.replace("description CAM\n", "description desk 4\n")
        self.decide("description", config=after, text="desk 4", before="x")
        self.refused("did not take", "description", config=CONFIG, text="desk 4", before="x")


class Answers(unittest.TestCase):
    """deploy/runner/ansible-playbook: an answer that Ansible would run as code never reaches it."""

    @classmethod
    def setUpClass(cls):
        loader = SourceFileLoader("guard", "deploy/runner/ansible-playbook")
        cls.guard = module_from_spec(spec_from_loader("guard", loader))
        loader.exec_module(cls.guard)

    def test_templates_are_refused_however_they_are_written(self):
        code = "{{ lookup('pipe', 'id') }}"
        answers = {"asset": code}, {"a": {"b": ["{% raw %}"]}}, {code: 1}, {"text": "{# x #}"}
        for value in [json.dumps(answer) for answer in answers] + [
            '{"asset": "\\u007b\\u007b 1 }}"}',
            f"asset={code}",
        ]:
            with self.subTest(value):
                self.assertTrue(self.guard.refused(["-i", "x", "--extra-vars", value, "job.yml"]))
                self.assertTrue(self.guard.refused(["-e", value]))

    def test_honest_answers_pass(self):
        value = {
            "operation": "port_description",
            "text": "AP: floor 2 (50%) #3",
            "semaphore_vars": {"a": {"b": {}}},
        }
        self.assertFalse(self.guard.refused(["job.yml", "--extra-vars", json.dumps(value)]))


if __name__ == "__main__":
    unittest.main()
