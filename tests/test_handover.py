"""Handing a switch over to a new owner: what goes, what stays, and that nobody is locked out on the way."""

import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from test_intent import EOS_INFO, LEAF

from lab.devices.ios.emulator import Shell, Switch, Terminal
from netops import Refused, handover, sections

ROOT = Path(__file__).resolve().parents[1]
SEED = (ROOT / "lab/devices/configs/lab-ios1.cfg").read_text(encoding="utf-8")
STANDARD = {
    name: yaml.safe_load((ROOT / f"standards/platforms/{name}.yml").read_text("utf-8"))["standard"]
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
        ):
            self.assertNotIn(gone, after)
        self.assertIn("aaa authentication login default local\n", after)
        self.assertEqual(
            sections.parse(sections.owned(after, STANDARD["ios"], ["vlans", "interfaces"])),
            sections.parse(sections.owned(before, STANDARD["ios"], ["vlans", "interfaces"])),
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
        self.assertEqual(plan["left"], ["10 permit ip 198.51.100.0/24 any"])
        self.assertNotRegex(plan["send"], r"lab-secret|0822455|\$6\$|1234abcd|5678abcd")
        self.assertIn(
            "no snmp-server community lab-secret", [x for c in plan["changes"] for x in c["lines"]]
        )

    def test_a_name_that_exists_with_other_rights_is_refused(self):
        taken = EOS + "username buyer privilege 1 secret sha512 $6$x\n"
        with self.assertRaisesRegex(ValueError, "choose another name"):
            handover.plan("eos", STANDARD["eos"], taken, "buyer")


@patch.dict(os.environ, {"NETOPS_STANDARDS_DIR": str(ROOT / "standards"), "TEMPLATE_SECRETS": "{}"})
class Gate(unittest.TestCase):
    RAW = {"info": EOS_INFO, "config": EOS}

    @patch("netops.backup.save", return_value="a" * 40)
    def test_plan_push_and_read_back(self, save):
        plan = handover.push(LEAF, self.RAW, "buyer")
        self.assertEqual(plan["write"]["login"], {"user": "buyer", "secret": "handover"})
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


if __name__ == "__main__":
    unittest.main()
