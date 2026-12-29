"""Handing a switch over to a new owner: what goes, what stays, and that nobody is locked out on the way."""

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from test_intent import EOS_INFO, LEAF, reviewed_window

from lab.devices.ios import contract
from lab.devices.ios.emulator import Shell, Switch, Terminal
from netops import Refused, handover, sections
from netops_inventory.model import inventory

ROOT = Path(__file__).resolve().parents[1]
CATALYST = next(d for d in inventory(ROOT / "lab/devices/inventory.yml") if d.name == "lab-ios1")
SEED = (ROOT / "lab/devices/configs/lab-ios1.cfg").read_text(encoding="utf-8")
STANDARD = {
    name: yaml.safe_load((ROOT / f"tests/example/standards/platforms/{name}.yml").read_text("utf-8"))[
        "standard"
    ]
    for name in ("eos", "ios")
}
IOS = (
    SEED.replace(
        "username admin",
        "aaa new-model\naaa authentication login default group tacacs+ local\n"
        "aaa authentication dot1x default group radius\naaa authorization exec default group tacacs+ local\n"
        "enable secret 9 $9$emulated$notarealhash\nusername admin",
        1,
    )
    .replace(
        "spanning-tree portfast", "authentication port-control auto\n mab\n spanning-tree portfast", 1
    )
    .replace(
        " transport input ssh",
        " access-class 10 in\n login authentication default\n transport input ssh",
    )
    .replace("vtp mode transparent", "vtp mode transparent\n!\ndot1x system-auth-control")
    .replace(
        "ip access-list standard",
        "ip access-list standard NETOPS-SNMP\n 10 permit 192.0.2.50\nip access-list standard",
        1,
    )
)
EOS = """hostname leaf-01
ip name-server vrf default 192.0.2.20
aaa authentication login default group tacacs+ local
aaa authorization exec default group tacacs+ local
no aaa root
username admin privilege 15 role network-admin secret sha512 $6$abc
daemon TerminAttr
   exec /usr/bin/TerminAttr -grpcaddr=0.0.0.0:6042
snmp-server community lab-secret ro
snmp-server user netops ops v3 localized f5717f auth sha 1234abcd priv aes 5678abcd
tacacs-server host 192.0.2.40 key 7 0822455D0A16
vlan 10
   name users
interface Ethernet1
   description to core
   dot1x pae authenticator
   switchport access vlan 10
management ssh
   idle-timeout 10
   ip access-group MGMT in
ip access-list MGMT
   10 permit ip 198.51.100.0/24 any
ip route 0.0.0.0/0 192.0.2.1
"""


class Plan(unittest.TestCase):
    def test_a_catalyst_keeps_switching_and_forgets_the_company(self):
        shell = Shell(Switch(IOS))
        before = shell.run("show running-config")
        plan = handover.plan("ios", STANDARD["ios"], before, "buyer")
        self.assertEqual(
            plan["confirm"], [f"no username {n}" for n in ("admin", "netops-ro", "netops-rw")]
        )
        shell.run("configure terminal")
        lines = [x for c in plan["changes"] for x in c["parents"] + c["lines"]]
        for line in lines:
            answer = shell.run(line.replace("<secret handover>", "Example-1"))
            self.assertNotRegex(answer, r"(?m)^%", line)
        screen = []
        terminal = Terminal(shell, screen.append)
        for line in plan["confirm"]:  # one key answers the question, as the job sends it
            terminal.feed(line + "\r")
            self.assertTrue("".join(screen).endswith("[confirm]"))
            terminal.feed("y")
            self.assertTrue(screen[-1].endswith("(config)#"))
        shell.run("end")
        after = shell.run("show running-config")
        again = handover.plan("ios", STANDARD["ios"], after, "buyer")
        self.assertEqual((again["changes"], again["confirm"]), ([], []), after)
        for gone in (
            "tacacs",
            "snmp-server",
            "netops-r",
            "ntp ",
            "banner",
            "access-class",
            "mab",
            "logging host",
            "192.0.2.50",  # this platform, in the access lists for SNMP too
        ):
            self.assertNotIn(gone, after)
        self.assertIn("aaa authentication login default local\n", after)
        self.assertEqual(
            sections.parse("ios", sections.owned(after, STANDARD["ios"], ["vlans", "interfaces"])),
            sections.parse("ios", sections.owned(before, STANDARD["ios"], ["vlans", "interfaces"])),
        )
        self.assertIn("ip address 192.168.254.1", after)

    def test_who_may_log_in_changes_before_the_server_that_is_asked_goes(self):
        lines = [
            x
            for c in handover.plan("ios", STANDARD["ios"], IOS, "buyer")["changes"]
            for x in c["lines"]
        ]
        new = "aaa authentication login default local"
        self.assertLess(
            lines.index("no aaa authentication login default group tacacs+ local"), lines.index(new)
        )
        self.assertLess(lines.index(new), lines.index("no tacacs server TAC1"))

    def test_a_line_the_switch_writes_by_itself_is_left_alone(self):
        plans = [
            handover.plan("ios", STANDARD["ios"], IOS.replace("ntp server", line, 1), "buyer")
            for line in (f"ntp clock-period {value}\nntp server" for value in (17179869, 17179901))
        ]
        self.assertEqual(plans[0], plans[1])
        self.assertIn("no ntp server", plans[0]["send"])
        self.assertNotIn("clock-period", plans[0]["send"])

    def test_an_arista_switch(self):
        plan = handover.plan("eos", STANDARD["eos"], EOS, "buyer")
        lines = [x.strip() for x in plan["send"].splitlines()]
        for wanted in (
            "username buyer privilege 15 role network-admin secret <secret handover>",
            "no username admin",
            "no daemon TerminAttr",
            "no tacacs-server host 192.0.2.40",
            "no snmp-server user netops ops v3",
            "no dot1x pae authenticator",
            "no ip access-group MGMT in",
        ):
            self.assertIn(wanted, lines)
        self.assertNotIn("no no aaa root", lines)
        # and each line that goes with them
        self.assertIn("   exec /usr/bin/TerminAttr -grpcaddr=0.0.0.0:6042", plan["goes"])
        self.assertIn("tacacs-server host 192.0.2.40 key <secret hidden>", plan["goes"])
        self.assertNotRegex("\n".join(plan["goes"]), r"lab-secret|0822455|\$6\$|1234abcd|5678abcd")
        self.assertEqual(plan["left"], ["10 permit ip 198.51.100.0/24 any"])
        self.assertNotRegex(plan["send"], r"lab-secret|0822455|\$6\$|1234abcd|5678abcd")
        self.assertIn(
            "no snmp-server community lab-secret", [x for c in plan["changes"] for x in c["lines"]]
        )

    def test_retained_key_chain_does_not_expose_key_material_in_review(self):
        for value in (
            "7 synthetic-value",
            "0 synthetic-value",
            "synthetic-value",
            "7   synthetic-value",
            "two words synthetic-value",
            "^synthetic-value^",
        ):
            with self.subTest(value=value):
                running = IOS + f"\nkey chain routing\n key 1\n  key-string {value}\n"
                plan = handover.plan("ios", STANDARD["ios"], running, "buyer")
                self.assertIn("key-string <secret hidden>", plan["left"])
                self.assertNotIn("synthetic-value", "\n".join(plan["left"]) + plan["send"])

    def test_a_name_that_exists_with_other_rights_is_refused(self):
        taken = EOS + "username buyer privilege 1 secret sha512 $6$x\n"
        with self.assertRaisesRegex(ValueError, "choose another name"):
            handover.plan("eos", STANDARD["eos"], taken, "buyer")


@patch.dict(
    os.environ,
    {"NETOPS_STANDARDS_DIR": str(ROOT / "tests/example/standards"), "TEMPLATE_SECRETS": "{}"},
)
class Gate(unittest.TestCase):
    RAW = {"info": EOS_INFO, "config": EOS + "end\n"}

    def setUp(self):
        reviewed_window(self)

    @patch("netops.backup.save", return_value="a" * 40)
    def test_plan_push_and_read_back(self, save):
        plan = handover.push(LEAF, self.RAW, "buyer")
        self.assertEqual(plan["write"]["login"], {"user": "buyer", "secret": "handover"})
        self.assertIn(
            "username admin privilege 15 role network-admin secret <secret hidden>", plan["goes"]
        )
        with self.assertRaisesRegex(Refused, "no password stored for handover"):
            handover.push(LEAF, self.RAW, "buyer", plan["sha256"])
        save.assert_not_called()
        with patch.dict(os.environ, {"TEMPLATE_SECRETS": '{"handover": "Example-1"}'}):
            self.assertEqual(handover.push(LEAF, self.RAW, "buyer", plan["sha256"])["backup"], "a" * 40)
        with self.assertRaisesRegex(Refused, "still differs") as refused:
            handover.push(LEAF, self.RAW, "buyer", plan["sha256"], verify=True)
        self.assertIsNone(re.search(r"lab-secret|0822455", str(refused.exception)))
        with self.assertRaisesRegex(Refused, "login name"):
            handover.push(LEAF, self.RAW, "Buyer 1")


@patch.dict(os.environ, {"NETOPS_STANDARDS_DIR": str(ROOT / "tests/example/standards")})
class Interrupted(unittest.TestCase):
    """A Catalyst handover that does not finish, on the emulated command line (no substitute for a spare switch)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name, "startup-config")
        self.store.write_text(IOS, encoding="utf-8")
        self.shell = Shell(Switch(IOS, store=self.store))
        reviewed_window(self, CATALYST.name, "EMU00000001")
        self.before = self.configuration(self.shell)

    @staticmethod
    def configuration(shell):
        return contract.configuration(shell.run("show running-config"))

    def restarted(self):
        return Shell(Switch(self.store.read_text(encoding="utf-8")))

    def gate(self, shell, *approval, **options):
        raw = {"info": shell.run("show version"), "config": shell.run("show running-config")}
        return handover.push(CATALYST, raw, "buyer", *approval, **options)

    def send(self, *, answered=True):
        """The job up to the read-back: countdown, lines, and (`answered`) the ones IOS asks about."""
        write = self.gate(self.shell)["write"]
        self.shell.run("configure terminal revert timer 5")
        self.shell.run("end")
        for change in write["changes"]:
            self.shell.run("configure terminal")
            for line in change["parents"] + change["lines"]:
                answer = self.shell.run(line.replace("<secret handover>", "Example-1"))
                self.assertNotRegex(answer, r"(?m)^%", line)
            self.shell.run("end")
        if answered:
            self.shell.run("configure terminal")
            terminal = Terminal(self.shell, lambda _: None)
            for item in write["confirm"]:
                terminal.feed(item["command"] + "\r")
                terminal.feed(item["answer"])
            self.shell.run("end")

    def test_what_nobody_confirms_is_undone_whole(self):
        for name, answered, rollback in (
            ("the read-back fails before the last lines", False, "configure revert now"),
            ("the job stops after the last line", True, None),
        ):
            with (
                self.subTest(name),
                patch("lab.devices.ios.emulator.time.monotonic", return_value=0) as clock,
            ):
                self.send(answered=answered)
                self.assertNotEqual(self.configuration(self.shell), self.before)
                if not answered:
                    with self.assertRaisesRegex(Refused, "no username admin"):
                        self.gate(self.shell, verify=True)
                if rollback:
                    self.shell.run(rollback)
                else:
                    clock.return_value = 301
                # A read-back that comes too late finds nothing left to keep.
                self.assertIn("No Rollback", self.shell.run("configure confirm"))
                self.assertEqual(self.configuration(self.shell), self.before)

    def test_only_a_saved_handover_survives_a_restart(self):
        self.send()
        self.assertEqual(self.configuration(self.restarted()), self.before, "during the countdown")
        self.assertEqual(self.gate(self.shell, verify=True)["status"], "verified running config")
        self.shell.run("configure confirm")
        self.assertEqual(self.configuration(self.restarted()), self.before, "confirmed is not saved")
        self.shell.run("write memory")
        restarted = self.restarted()
        self.assertEqual(self.configuration(restarted), self.configuration(self.shell))
        self.assertEqual(self.gate(restarted, verify=True)["status"], "verified running config")

    @patch("netops.backup.save")
    def test_a_switch_that_cannot_undo_it_is_refused_before_anything(self, save):
        for line in ("configure terminal", "no archive", "end"):
            self.shell.run(line)
        with self.assertRaisesRegex(Refused, "no configuration archive"):
            self.gate(self.shell, "0" * 64)
        save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
