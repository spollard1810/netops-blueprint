"""NetBox intent push: owned sections and exact lines (netops.sections), the push gate (netops.intent), and the
configlets that turn NetBox data into those sections."""

import io
import json
import os
import random
import re
import subprocess
import tempfile
import unittest
from contextlib import chdir
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from jinja2 import FileSystemLoader
from jinja2.sandbox import SandboxedEnvironment

from netops import Refused, change, cli, intent, sections, standard
from netops_inventory import contexts
from netops_inventory.model import inventory

ROOT = Path(__file__).resolve().parents[1]
LEAF = next(d for d in inventory(ROOT / "examples/inventory.yml") if d.name == "leaf-01")
EOS_INFO = "Arista DCS-7050SX3-48YC8-F\nSerial number: LAB1004\nSoftware image version: 4.32.2F"
STANDARD = yaml.safe_load(
    (ROOT / "tests/example/standards/platforms/eos.yml").read_text(encoding="utf-8")
)["standard"]

# A switch as EOS prints it: two VLANs, a routed uplink, an access port, a trunk, an unused port, plus lines no
# pushed section owns (spanning-tree, the routed port's address).
RUNNING = """hostname leaf-01
spanning-tree mode mstp
!
vlan 10
   name users
   state active
!
vlan 20
   name servers
!
interface Ethernet1
   description core-01 Ethernet3
   no switchport
   ip address 192.0.2.1/31
!
interface Ethernet2
   description users access port
   switchport access vlan 10
   spanning-tree portfast
!
interface Ethernet3
   description to leaf-02
   switchport trunk allowed vlan 10,20
   switchport mode trunk
!
interface Ethernet4
!
interface Management1
   ip address 10.0.0.5/24
"""


def agreed(config, rules=STANDARD, platform="eos"):
    """What NetBox keeps after a look at a switch that has exactly what NetBox says."""
    return sections.settle(platform, rules, config, config, "")


def planned(platform, rules, running, intended, both=None, **more):
    """A plan for a switch that had what NetBox said, `both` or what it still has, before NetBox was changed."""
    before = agreed(both or running, rules, platform)
    return sections.plan(platform, rules, running, intended, before, **more)


def owned_text(config):
    return sections.text(sections.owned(config, STANDARD, STANDARD["push"]))


def netbox(intended, both=RUNNING, scope=None):
    """NetBox for a push (`intent.rendered`): it renders `intended`, and the switch and it last had `both` the same."""
    return lambda *_: {"id": 7, "config": intended, "agreed": agreed(both), "scope": scope}


def reviewed_window(case, device=LEAF.name, serial="LAB1004"):
    """For a test that sends: a change window of its own that is open whenever it runs."""
    folder = tempfile.TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    path = Path(folder.name, "intent-windows.yml")
    row = {
        "device": device,
        "serial": serial,
        "owner": "network-team",
        "ticket": "CHG-1",
        "start": "2000-01-01T00:00:00Z",
        "end": "9999-01-01T00:00:00Z",
    }
    path.write_text(yaml.safe_dump([row]), encoding="utf-8")
    case.enterContext(patch.object(intent, "WINDOWS", path))
    case.enterContext(patch.object(intent, "_revision", return_value="b" * 40))
    return path


class Sections(unittest.TestCase):
    def test_only_owned_lines_of_owned_blocks_are_compared(self):
        self.assertEqual(
            owned_text(RUNNING),
            "vlan 10\n   name users\nvlan 20\n   name servers\n"
            "interface Ethernet1\n   description core-01 Ethernet3\n"
            "interface Ethernet2\n   description users access port\n   switchport access vlan 10\n"
            "interface Ethernet3\n   description to leaf-02\n   switchport trunk allowed vlan 10,20\n"
            "   switchport mode trunk\n"
            "interface Ethernet4\n",
        )

    def test_a_new_value_replaces_the_old_one_without_negating_it_first(self):
        intended = RUNNING.replace("allowed vlan 10,20", "allowed vlan 10,20,30").replace(
            "users access port", "users port"
        )
        changes = planned("eos", STANDARD, RUNNING, intended)["changes"]
        self.assertEqual(
            changes,
            [
                {"parents": ["interface Ethernet2"], "lines": ["description users port"]},
                {
                    "parents": ["interface Ethernet3"],
                    "lines": ["switchport trunk allowed vlan add 30"],
                },
            ],
        )

    def test_removing_values_negates_them_and_a_description_without_its_text(self):
        intended = RUNNING.replace("   description users access port\n", "").replace(
            "   switchport access vlan 10\n", ""
        )
        changes = planned("eos", STANDARD, RUNNING, intended)["changes"]
        self.assertEqual(
            changes,
            [
                {
                    "parents": ["interface Ethernet2"],
                    "lines": ["no description", "no switchport access vlan 10"],
                }
            ],
        )

    def test_a_vlan_exists_before_a_port_uses_it_and_goes_after_the_last_port_left(self):
        intended = (
            RUNNING.replace("vlan 20\n   name servers\n", "vlan 30\n")
            .replace("switchport access vlan 10", "switchport access vlan 30")
            .replace("allowed vlan 10,20", "allowed vlan 10")
        )
        plan = planned("eos", STANDARD, RUNNING, intended)
        self.assertEqual(plan["changes"][0], {"parents": [], "lines": ["vlan 30"]})
        self.assertEqual(plan["changes"][-1], {"parents": [], "lines": ["no vlan 20"]})
        self.assertEqual(
            sections.render(plan["rollback"]).splitlines()[-1],
            "no vlan 30",
            "rollback removes the new VLAN",
        )

    def test_the_whole_configuration_with_only_the_changes_marked(self):
        intended = (
            RUNNING.replace("access vlan 10", "access vlan 20")
            .replace("   description to leaf-02\n", "")
            .replace(
                "interface Ethernet4\n", "interface Ethernet4\n   description spare\n   shutdown\n"
            )
            .replace("!\nvlan 20\n", "!\nvlan 15\n   name printers\n!\nvlan 20\n")
        )
        rows = sections.highlight(RUNNING, STANDARD, intended)
        self.assertEqual("".join(f"{line}\n" for mark, line in rows if mark != "+"), RUNNING)
        self.assertEqual(
            [row for row in rows if row[0] != " "],
            [
                ("+", "vlan 15"),
                ("+", "   name printers"),
                ("-", "   switchport access vlan 10"),
                ("+", "   switchport access vlan 20"),
                ("-", "   description to leaf-02"),
                ("+", "   description spare"),
                ("+", "   shutdown"),
            ],
        )
        after = "".join(f"{line}\n" for mark, line in rows if mark != "-")
        self.assertEqual(planned("eos", STANDARD, after, intended)["changes"], [])
        self.assertIn("interface Ethernet4", [line for _, line in sections.changed_blocks(rows)])
        self.assertNotIn("hostname leaf-01", [line for _, line in sections.changed_blocks(rows)])
        same = sections.highlight(RUNNING, STANDARD, RUNNING)
        self.assertEqual({mark for mark, _ in same}, {" "})
        self.assertEqual(sections.changed_blocks(same), [])

    def test_a_removed_vlan_is_marked_even_when_the_switch_prints_it_in_a_group(self):
        running = "vtp mode transparent\nvlan 20,30\n!\ninterface GigabitEthernet1/0/1\n switchport trunk allowed vlan 1-5\n switchport trunk allowed vlan add 9\n switchport mode trunk\nend\n"
        standard = yaml.safe_load(
            (ROOT / "tests/example/standards/platforms/ios.yml").read_text("utf-8")
        )["standard"]
        rows = sections.highlight(running, standard, running.replace("vlan 20,30", "vlan 20"))
        self.assertEqual([row for row in rows if row[0] != " "], [("-", "vlan 30")])
        self.assertIn((" ", " switchport trunk allowed vlan add 9"), rows, "printed as the switch does")

    def test_a_port_that_only_one_side_has_is_left_alone_and_stops_nothing(self):
        """Somebody plugged in a line card: a push for another port still works, and touches neither."""
        less = RUNNING.replace("interface Ethernet4\n", "")
        renamed = "description renamed"
        for running, intended, where in (
            (RUNNING, less.replace("description users access port", renamed), "only on the switch"),
            (less, RUNNING.replace("description users access port", renamed), "only in NetBox"),
        ):
            both = less if where == "only on the switch" else running
            plan = planned("eos", STANDARD, running, intended, both=both)
            self.assertEqual([line for c in plan["changes"] for line in c["lines"]], [renamed])
            self.assertEqual(plan["left"], [f"interface Ethernet4: {where}"])

    def test_vlan_lists_print_like_the_switch(self):
        self.assertEqual(sections.vlan_list([40, 10, 11, 20, 21, 22], "eos"), "10-11,20-22,40")
        self.assertEqual(sections.vlan_list([10, 11, 20, 21, 22], "ios"), "10,11,20-22")
        self.assertEqual(sections.vlan_list([], "eos"), "none")


@patch.dict(os.environ, {"NETOPS_STANDARDS_DIR": str(ROOT / "tests/example/standards")})
class Lockout(unittest.TestCase):
    """A push never cuts the switch off, and never removes a VLAN someone it does not know still uses."""

    IOS = yaml.safe_load(
        (ROOT / "tests/example/standards/platforms/ios.yml").read_text(encoding="utf-8")
    )["standard"]
    SWITCH = """hostname access-1
archive
 path flash:netops-archive
vtp mode transparent
vlan 10
 name users
vlan 30
 name voice
vlan 99
 name management
interface Port-channel1
 switchport trunk allowed vlan 10,99
 switchport mode trunk
interface GigabitEthernet1/0/1
 description desk
 switchport access vlan 10
 switchport mode access
 switchport voice vlan 30
interface GigabitEthernet1/0/2
 switchport access vlan 10
 switchport mode access
interface GigabitEthernet1/0/23
 switchport trunk allowed vlan 10,99
 switchport mode trunk
 channel-group 1 mode active
interface GigabitEthernet1/0/24
 description core
 switchport trunk allowed vlan 10,30,99
 switchport mode trunk
interface Vlan99
 ip address 192.0.2.10 255.255.255.0
end
"""

    def plan(self, *swaps, switch=SWITCH, platform="ios", rules=None, address="192.0.2.10", **more):
        intended = switch
        for old, new in swaps:
            self.assertEqual(intended.count(old), 1, old)
            intended = intended.replace(old, new)
        found = planned(platform, rules or self.IOS, switch, intended, address=address, **more)
        return found["changes"]

    def refused(self, *swaps, **more):
        with self.assertRaisesRegex(ValueError, "may be the way to this switch") as found:
            self.plan(*swaps, **more)
        return str(found.exception)

    def test_ordinary_changes_pass(self):
        self.plan(
            ("description core", "description core-1"),
            ("allowed vlan 10,30,99", "allowed vlan 10,20,99"),
        )
        self.plan(("interface GigabitEthernet1/0/2\n", "interface GigabitEthernet1/0/2\n shutdown\n"))

    def test_the_way_to_the_switch_is_kept(self):
        up = "interface GigabitEthernet1/0/24\n description core\n"
        for swap in (
            (up, up + " shutdown\n"),
            ("allowed vlan 10,30,99", "allowed vlan 10,30"),
            (" switchport trunk allowed vlan 10,30,99\n switchport mode trunk\n", ""),
            (up, up + " switchport trunk native vlan 10\n"),
        ):
            # One documented cable says nothing about the others.
            for uplinks in ((), ("GigabitEthernet1/0/24",), ("GigabitEthernet1/0/2",)):
                with self.subTest(swap=swap, uplinks=uplinks):
                    self.assertNotIn("once the cable", self.refused(swap, uplinks=uplinks))
        self.plan(("allowed vlan 10,30,99", "allowed vlan 10,30"), ap_ports=("GigabitEthernet1/0/24",))

    def test_on_the_way_only_what_is_known_to_be_harmless_is_sent(self):
        up = "interface GigabitEthernet1/0/24\n description core\n"
        down = self.SWITCH.replace(up, up + " shutdown\n")
        self.assertEqual(self.plan((" shutdown\n", ""), switch=down)[0]["lines"], ["no shutdown"])
        lines = " ! port template edge\n spanning-tree portfast\n"
        self.assertIn("1/0/24 may be", self.refused((up, up + lines)))
        self.plan((" description desk\n", " description desk\n" + lines))
        # A cable to a switch behind this one: its VLANs may change, the port stays as it is.
        port = "interface GigabitEthernet1/0/1\n"
        lab = f"{port} switchport trunk allowed vlan 10\n switchport mode trunk\n"
        switch = self.SWITCH.replace("end\n", lab.replace("1/0/1", "1/0/9") + "end\n")
        for new, stays in (("vlan 10,30", True), ("vlan 10\n switchport trunk native vlan 30", False)):
            swap = ("allowed vlan 10\n", f"allowed {new}\n")
            check = self.plan if stays else self.refused
            check(swap, switch=switch, uplinks=("GigabitEthernet1/0/9",))

    def test_a_port_channel_member_is_the_way_when_its_port_channel_is(self):
        member = "interface GigabitEthernet1/0/23\n"
        self.refused((member, member + " shutdown\n"))
        # EOS writes the VLANs only into the port-channel.
        switch = """vlan 99
interface Port-Channel1
   switchport trunk allowed vlan 10,99
   switchport mode trunk
interface Ethernet1
   channel-group 1 mode active
interface Ethernet2
   channel-group 2 mode active
interface Vlan99
   ip address 192.0.2.10/24
"""
        eos = {"switch": switch, "platform": "eos", "rules": STANDARD}
        self.refused(("interface Ethernet1\n", "interface Ethernet1\n   shutdown\n"), **eos)
        self.plan(("interface Ethernet2\n", "interface Ethernet2\n   shutdown\n"), **eos)

    FLAT = """archive
 path flash:netops-archive
vtp mode transparent
vlan 10
 name office
interface GigabitEthernet0/1
 switchport access vlan 10
 switchport mode access
interface GigabitEthernet0/2
 switchport access vlan 10
 switchport mode access
interface GigabitEthernet0/3
 switchport access vlan 20
 switchport mode access
interface GigabitEthernet0/4
interface Vlan10
 ip address 192.0.2.10 255.255.255.0
end
"""

    def test_without_a_trunk_every_port_in_the_vlan_of_the_switch_could_be_the_way(self):
        def down(number):
            port = f"interface GigabitEthernet0/{number}\n"
            return port, port + " shutdown\n"

        for number in (1, 4):  # 4 has no mode: it becomes a trunk when the other side wants one
            self.assertIn("once the cable", self.refused(down(number), switch=self.FLAT))
        self.plan(down(3), switch=self.FLAT)
        self.plan(down(1), switch=self.FLAT, uplinks=("GigabitEthernet0/2",))
        self.refused(down(2), switch=self.FLAT, uplinks=("GigabitEthernet0/2",))
        # A cable to a port that cannot be the way does not answer the question.
        self.refused(down(1), switch=self.FLAT, uplinks=("GigabitEthernet0/3",))
        trunk = "interface GigabitEthernet0/4\n switchport mode trunk\n"
        self.plan(down(1), switch=self.FLAT.replace("interface GigabitEthernet0/4\n", trunk))

    def test_a_cable_to_another_switch_does_not_hide_the_other_ways(self):
        """The documented cable may lead to a switch behind this one."""
        port = "interface GigabitEthernet0/1\n"
        dhcp = self.FLAT.replace("ip address 192.0.2.10 255.255.255.0", "ip address dhcp")
        for switch, address in ((self.FLAT, "192.0.2.10"), (dhcp, "192.0.2.10"), (self.FLAT, "")):
            for number, named in ((1, True), (3, False)):
                with self.subTest(address=address, dhcp=switch is dhcp, port=number):
                    head = port.replace("1\n", f"{number}\n")
                    intended = switch.replace(head, head + " shutdown\n")
                    more = {"address": address, "uplinks": ("GigabitEthernet0/2",)}
                    know = planned("ios", self.IOS, switch, intended, **more)["know"]
                    self.assertEqual("could be reached through it" in " ".join(know), named)

    def test_a_routed_port_is_always_a_way(self):
        routed = (
            "interface GigabitEthernet1/0/2\n no switchport\n ip address 198.51.100.1 255.255.255.254\n"
        )
        switch = self.SWITCH.replace(
            "interface GigabitEthernet1/0/2\n switchport access vlan 10\n switchport mode access\n",
            routed,
        )
        swap = ("interface GigabitEthernet1/0/2\n", "interface GigabitEthernet1/0/2\n shutdown\n")
        self.refused(swap, switch=switch)
        loopback = switch.replace(
            "end\n", "interface Loopback0\n ip address 10.0.0.1 255.255.255.255\nend\n"
        )
        self.refused(swap, switch=loopback, address="10.0.0.1")
        self.plan(("vlan 10,30,99", "vlan 10,30"), switch=loopback, address="10.0.0.1")
        own = switch.replace(
            "end\n", "interface GigabitEthernet0/0\n ip address 10.0.0.1 255.0.0.0\nend\n"
        )
        self.plan(swap, switch=own, address="10.0.0.1")

    def test_a_vlan_that_goes_is_named_for_the_trunks_without_a_list(self):
        switch = self.SWITCH.replace(
            "interface Port-channel1\n switchport trunk allowed vlan 10,99\n",
            "interface Port-channel1\n",
        ).replace("vlan 99\n", "vlan 40\nvlan 99\n", 1)
        for vlan, trunks in (("vlan 40\n", "Port-channel1"), (None, None)):
            intended = switch.replace(vlan, "") if vlan else switch
            know = planned("ios", self.IOS, switch, intended, address="192.0.2.10")["know"]
            self.assertEqual(bool(know), bool(vlan))
            for line in know:
                self.assertIn("VLAN 40 goes from this switch", line)
                self.assertTrue(line.endswith(f"VLANs: {trunks}"), line)

    def test_a_vlan_in_use_outside_the_pushed_lines_stays(self):
        gone = ("vlan 30\n name voice\n", "")
        with self.assertRaisesRegex(ValueError, "VLAN 30 is still used by GigabitEthernet1/0/1"):
            self.plan(gone)
        with self.assertRaisesRegex(ValueError, "VLAN 99 is still used by Port-channel1.*by Vlan99"):
            self.plan(("vlan 99\n name management\n", ""))

    def test_the_primary_vlan_of_a_private_one_stays(self):
        switch = "vlan 100\n   name all\nvlan 101\n   name guests\n   private-vlan isolated primary vlan 100\n"
        with self.assertRaisesRegex(ValueError, "VLAN 100 is still used by `vlan 101`"):
            self.plan(("vlan 100\n   name all\n", ""), switch=switch, platform="eos", rules=STANDARD)

    def test_the_voice_vlan_of_a_port_template_can_get_another_number(self):
        number = (
            ("vlan 30\n name voice\n", "vlan 31\n name voice\n"),
            ("allowed vlan 10,30,99", "allowed vlan 10,31,99"),
        )
        port = "interface GigabitEthernet1/0/1\n"
        template = (port, f"{port} ! port template dot1x\n")
        voice = ("switchport voice vlan 30", "switchport voice vlan 31")
        lines = sections.render(self.plan(*number, template, voice)).splitlines()
        self.assertEqual([lines[0], lines[-1]], ["vlan 31", "no vlan 30"])
        self.assertIn(f"{port}   switchport voice vlan 31\n", "\n".join(lines))
        # Without a template that line is the switch's own, and a template may still name the old one.
        for kept in (number, (*number, template)):
            with self.assertRaisesRegex(ValueError, "VLAN 30 is still used by GigabitEthernet1/0/1,"):
                self.plan(*kept)

    def test_an_ipv6_management_port_is_kept_however_the_switch_writes_it(self):
        port = "interface GigabitEthernet1/0/2\n"
        switch = self.SWITCH.replace(port, port + " no switchport\n ipv6 address 2001:DB8::A/64\n")
        intended = switch.replace(port, port + " shutdown\n")
        with self.assertRaisesRegex(ValueError, "1/0/2 may be the way to this switch"):
            planned(
                "ios",
                self.IOS,
                switch,
                intended,
                address="2001:db8::a",
                uplinks=("GigabitEthernet1/0/24",),
            )

    def test_port_channel_members_are_left_to_the_port_channel(self):
        member = "allowed vlan 10,99\n switchport mode trunk\n channel-group"
        with self.assertRaisesRegex(ValueError, "1/0/23 belongs to a port-channel"):
            self.plan((member, member.replace("10,99", "10,30,99")))
        self.plan(
            ("interface GigabitEthernet1/0/23\n", "interface GigabitEthernet1/0/23\n description lag\n")
        )

    def test_a_switch_cloudvision_manages_is_refused_whatever_the_settings_say(self):
        agent = "daemon TerminAttr\n   exec /usr/bin/TerminAttr -cvaddr=192.0.2.9:9910 -taillogs\n   no shutdown\n"
        with self.assertRaisesRegex(ValueError, "CloudVision manages"):
            planned("eos", STANDARD, agent + RUNNING, RUNNING)
        raw = {"info": EOS_INFO, "config": agent + RUNNING + "end\n"}
        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            Path("inventory").mkdir()
            Path("inventory/onboarding.yml").write_text(
                "management_networks: [192.0.2.0/24]\ncloudvision_exceptions: {leaf-01: 9999-01-01}\n"
            )
            with self.assertRaisesRegex(Refused, "CloudVision manages"):
                intent.push(LEAF, raw, render=netbox(RUNNING))
        collector = agent.replace("-cvaddr=192.0.2.9:9910", "-grpcaddr=0.0.0.0:6042")
        planned("eos", STANDARD, collector + RUNNING, RUNNING)

    def test_long_vlan_lists_are_sent_as_differences(self):
        odd = ",".join(str(v) for v in range(101, 401, 2))
        old = f"interface GigabitEthernet1/0/9\n switchport trunk allowed vlan {odd}\n switchport mode trunk\n"
        new = old.replace("vlan 101,103,", "vlan 101,104,")
        running, intended = (self.SWITCH.replace("end\n", x + "end\n") for x in (old, new))
        plan = planned("ios", self.IOS, running, intended)
        self.assertEqual(
            plan["changes"][0]["lines"],
            ["switchport trunk allowed vlan add 104", "switchport trunk allowed vlan remove 103"],
        )
        bare = self.SWITCH.replace("end\n", "interface GigabitEthernet1/0/9\nend\n")
        plan = planned("ios", self.IOS, bare, running)
        lines = [x for x in plan["changes"][0]["lines"] if "allowed" in x]
        self.assertTrue(lines[0].startswith("switchport trunk allowed vlan 101,"))
        self.assertTrue(all(x.startswith("switchport trunk allowed vlan add ") for x in lines[1:]))
        self.assertLess(max(map(len, lines)), 240)
        self.assertEqual(",".join(x.split()[-1] for x in lines), odd)
        self.assertIn("no switchport trunk allowed vlan", plan["rollback"][0]["lines"])

    def test_the_archive_ios_undoes_a_change_with_is_on_the_switch(self):
        path = " path flash:netops-archive\n"
        swap = (" description desk\n", " description desk 1\n")
        for other in ("bootflash:x", "flash0:/archive/$h-$t"):
            self.plan(swap, switch=self.SWITCH.replace(path, f" path {other}\n"))
        for server in ("tftp://10.0.0.1/$h", "scp:a", "HTTPS://10.0.0.1/a"):
            with self.subTest(server), self.assertRaisesRegex(ValueError, "archive is on a server"):
                self.plan(swap, switch=self.SWITCH.replace(path, f" path {server}\n"))
        with self.assertRaisesRegex(ValueError, "no configuration archive"):
            self.plan(swap, switch=self.SWITCH.replace(path, ""))


class Standard(unittest.TestCase):
    """Blocks of the standard somebody chooses to push, and the passwords in them."""

    IOS = Lockout.IOS

    def lines(self, platform, rules, running, intended, *names, **more):
        running = "archive\n path flash:a\n" + running
        plan = planned(platform, rules, running, intended, names=names, **more)
        return sections.render(plan["changes"]).splitlines(), sections.render(plan["rollback"])

    def test_a_new_contact_is_not_removed_with_the_old_one(self):
        old, new = "snmp-server contact old\nsnmp-server location A\n", "snmp-server contact new\n"
        for platform, rules in (("eos", STANDARD), ("ios", self.IOS)):
            sent, _ = self.lines(platform, rules, old, new, "snmp")
            self.assertEqual(sent, ["snmp-server contact new", "no snmp-server location A"])

    def test_servers_are_added_before_the_old_ones_go(self):
        sent, _ = self.lines("ios", self.IOS, "ntp server 192.0.2.1\n", "ntp server 192.0.2.2\n", "ntp")
        self.assertEqual(sent, ["ntp server 192.0.2.2", "no ntp server 192.0.2.1"])

    def test_another_line_about_the_same_server_goes_before_the_new_one_comes(self):
        host, key = "tacacs-server host 192.0.2.1", " key <secret tacacs>"
        for old, new in ((host, host + key), (host + " timeout 5", host + key)):
            sent, _ = self.lines("eos", STANDARD, old + "\n", new + "\n", "aaa")
            self.assertEqual(sent, ["no " + old, new])
        old, new = "ntp server 192.0.2.1 prefer\n", "ntp server 192.0.2.1\nntp server 192.0.2.10\n"
        sent, _ = self.lines("eos", STANDARD, old, new, "ntp")
        self.assertEqual(sent, ["no " + old.strip(), *new.splitlines()])

    def test_a_server_with_an_ipv6_address_is_not_removed_with_its_old_option(self):
        server = "ntp server 2001:DB8::1"
        sent, _ = self.lines("ios", self.IOS, f"{server} prefer\n", f"{server}\n", "ntp")
        self.assertEqual(sent, [f"no {server} prefer", server])
        for line, subject in (
            ("logging host ipv6 2001:DB8::5 transport tcp", "logging host ipv6 2001:DB8::5"),
            ("snmp-server host 2001:db8::1:2 version 3 priv x", "snmp-server host 2001:db8::1:2"),
            ("snmp-server host 10.0.0.1 version 3 priv x", "snmp-server host 10.0.0.1"),
            ("clock timezone CET 1 0", "clock timezone CET 1 0"),
        ):
            self.assertEqual(sections._subject(line), subject)

    def test_lines_below_lines_of_a_block_are_sent_where_they_belong(self):
        rules = self.IOS | {
            "order": [*self.IOS["order"], "policy"],
            "offer": ["policy"],
            "blocks": self.IOS["blocks"] | {"policy": {"owns": "^policy-map "}},
        }
        voice = " class VOICE\n  priority percent 10\n  police 128000\n   conform-action transmit\n"
        have = "policy-map ACCESS\n class class-default\n  fair-queue\n"
        want = f"policy-map ACCESS\n{voice} class class-default\n  bandwidth 5\n"
        plan = planned(
            "ios", rules, "archive\n path flash:a\n" + have, want, names=["policy"], exact=True
        )
        self.assertEqual(
            plan["changes"],
            [
                {"parents": ["policy-map ACCESS", "class VOICE"], "lines": ["priority percent 10"]},
                {
                    "parents": ["policy-map ACCESS", "class VOICE", "police 128000"],
                    "lines": ["conform-action transmit"],
                },
                {
                    "parents": ["policy-map ACCESS", "class class-default"],
                    "lines": ["no fair-queue", "bandwidth 5"],
                },
            ],
        )
        self.assertEqual(
            sections.render(plan["changes"][:2]).splitlines(),
            [
                "policy-map ACCESS",
                "   class VOICE",
                "      priority percent 10",
                "policy-map ACCESS",
                "   class VOICE",
                "      police 128000",
                "         conform-action transmit",
            ],
        )
        again = "archive\n path flash:a\n" + want
        self.assertEqual(
            planned("ios", rules, again, want, names=["policy"], exact=True)["changes"], []
        )

    def test_access_list_lines_go_by_their_number(self):
        acl = "ip access-list standard SNMP-ACL\n 10 permit 192.0.2.50\n 20 deny   any log\n"
        sent, _ = self.lines("ios", self.IOS, acl, acl.replace(".50", ".51"), "snmp_acl")
        self.assertEqual(
            [line.strip() for line in sent],
            ["ip access-list standard SNMP-ACL", "no 10", "10 permit 192.0.2.51"],
        )

    def test_only_what_the_standard_offers_and_nothing_else_is_touched(self):
        with self.assertRaisesRegex(ValueError, "does not offer hostname"):
            self.lines("ios", self.IOS, "hostname a\n", "hostname b\n", "hostname")
        both = "hostname a\nlogging host 192.0.2.3\n"
        self.assertEqual(self.lines("ios", self.IOS, both, "hostname b\n", "ntp"), ([], ""))

    def test_a_password_is_a_name_until_it_is_sent(self):
        want = "tacacs server A\n address ipv4 192.0.2.1\n key <secret tacacs>\n"
        for shown in (
            "key 7 0822455D0A16",
            "key <secret hidden>",
            "key 7 <secret hidden>",
            "key plain",
        ):
            have = want.replace("key <secret tacacs>", shown)
            with self.subTest(shown):
                self.assertEqual(self.lines("ios", self.IOS, have, want, "aaa"), ([], ""))
                sent, back = self.lines("ios", self.IOS, have, want, "aaa", resend=True)
                self.assertEqual([x.strip() for x in sent], ["tacacs server A", "key <secret tacacs>"])
                running = "archive\n path flash:a\n" + have
                plan = planned("ios", self.IOS, running, want, names=["aaa"], resend=True)
                self.assertRegex(plan["know"][0], "^password tacacs: sent again .* whatever password")
        sent, _ = self.lines("ios", self.IOS, "", want, "aaa")
        self.assertIn("key <secret tacacs>", sent[-1])

    def test_a_plan_never_shows_what_the_switch_has_as_password(self):
        have = "tacacs-server host 192.0.2.1 key 7 0822455D0A16\ntacacs-server host 192.0.2.2 key 7 070C285F4D06\n"
        want = "tacacs-server host 192.0.2.1 key <secret tacacs>\n"
        sent, back = self.lines("eos", STANDARD, have, want, "aaa")
        self.assertEqual(sent, ["no tacacs-server host 192.0.2.2"])
        self.assertEqual(back, "tacacs-server host 192.0.2.2 key <secret hidden>\n")

    def test_text_somebody_typed_never_becomes_a_password(self):
        """`description <secret tacacs>` in NetBox would write the password where every reader sees it, and the
        read-back would call that converged."""
        port = "interface GigabitEthernet1/0/1\n"
        for old, new, block in (
            (port, port + " description <secret tacacs>\n", "interfaces"),
            (port + " description x\n", port + " description pre <secret tacacs> post\n", "interfaces"),
            (
                port + " description 0822455D0A16\n",
                port + " description <secret tacacs>\n",
                "interfaces",
            ),
            ("vlan 10\n", "vlan 10\n name <secret tacacs>\n", "vlans"),
            ("", "snmp-server location <secret tacacs>\n", "snmp"),
        ):
            with (
                self.subTest(new=new, old=old),
                self.assertRaisesRegex(ValueError, "cannot hold a password"),
            ):
                self.lines("ios", self.IOS, "vtp mode transparent\n" + old, new, block)
        # Taking such a text off the switch repeats nothing of it.
        named = "vtp mode transparent\nvlan 10\n name <secret tacacs>\n"
        sent, _ = self.lines("ios", self.IOS, named, "vlan 10\n", "vlans")
        self.assertEqual(sent, ["vlan 10", "   no name"])

    def test_the_templates_name_the_password_only_for_the_push(self):
        device = standard.record("sw", "ios", "hq", "access", "C9300")
        context = standard.values(ROOT, "ios", "hq") | {
            "aaa": {"tacacs": [{"name": "A", "address": "192.0.2.1"}]}
        }
        context["standard"] = context["standard"] | {"order": ["aaa"]}
        self.assertIn(" key <secret hidden>\n", standard.render(ROOT, device, context))
        named = standard.render(ROOT, device, context | {"for_push": True})
        self.assertIn(" key <secret tacacs>\n", named)
        with self.assertRaisesRegex(ValueError, "small letters"):
            sections.secret("My Key")


@patch.dict(os.environ, {"NETOPS_STANDARDS_DIR": str(ROOT / "tests/example/standards")})
class ChangedByHand(unittest.TestCase):
    """People change switches by hand. A push never takes that back; NetBox shows it and a person decides."""

    IOS = Lockout.IOS
    HAND = RUNNING.replace("users access port", "moved to room 12")

    def plan(self, running, intended, both=RUNNING, platform="eos", rules=STANDARD, **more):
        return planned(platform, rules, running, intended, both, **more)

    def test_what_somebody_typed_on_the_switch_stays_and_is_listed(self):
        for running in (
            self.HAND,
            RUNNING.replace("   description users access port\n", ""),
            RUNNING.replace("access vlan 10", "access vlan 20"),
            RUNNING.replace("interface Ethernet4\n", "interface Ethernet4\n   shutdown\n"),
            RUNNING.replace("allowed vlan 10,20", "allowed vlan 10"),
            RUNNING.replace("allowed vlan 10,20", "allowed vlan 10,20,30"),
            RUNNING.replace("   switchport trunk allowed vlan 10,20\n   switchport mode trunk\n", ""),
            RUNNING.replace("vlan 20\n   name servers\n", ""),
            RUNNING.replace("name servers", "name dmz"),
            RUNNING.replace("!\nvlan 20\n", "!\nvlan 15\n   name printers\n!\nvlan 20\n"),
        ):
            with self.subTest(running):
                plan = self.plan(running, RUNNING)
                self.assertEqual((plan["changes"], plan["rollback"]), ([], []))
                self.assertEqual(len(plan["left"]), 1)
        self.assertEqual(
            self.plan(self.HAND, RUNNING)["left"],
            [
                "interface Ethernet2: the switch has description moved to room 12, "
                "NetBox description users access port"
            ],
        )

    def test_a_push_for_one_port_leaves_the_others_as_somebody_made_them(self):
        hand = self.HAND.replace("allowed vlan 10,20", "allowed vlan 10,20,30")
        intended = RUNNING.replace("interface Ethernet4\n", "interface Ethernet4\n   description new\n")
        plan = self.plan(hand, intended)
        self.assertEqual(
            plan["changes"], [{"parents": ["interface Ethernet4"], "lines": ["description new"]}]
        )
        self.assertEqual(len(plan["left"]), 2)

    def test_two_different_changes_of_one_value_are_a_question(self):
        intended = RUNNING.replace("users access port", "users port")
        with self.assertRaisesRegex(
            ValueError,
            "changed on the switch and in NetBox.*Ethernet2: the switch has description moved to room 12, "
            "NetBox description users port.*Changed on switches",
        ):
            self.plan(self.HAND, intended)
        self.assertEqual(self.plan(intended, intended)["left"], [], "both changed it to the same")
        elsewhere = self.plan(self.HAND, intended, scope={"interface Ethernet4"})
        self.assertEqual((elsewhere["changes"], elsewhere["left"]), ([], []))

    def test_the_vlans_of_a_trunk_are_changed_one_by_one(self):
        for hand, wanted, sent in (
            ("10,20,30", "10,20,40", ["add 40"]),
            ("10", "10,20,40", ["add 40"]),
            ("10,20,30", "10", ["remove 20"]),
            ("10,20,40", "10,40", ["remove 20"]),
            ("20", "10", ["remove 20"]),
        ):
            with self.subTest(hand=hand, wanted=wanted):
                plan = self.plan(
                    RUNNING.replace("vlan 10,20", f"vlan {hand}"),
                    RUNNING.replace("vlan 10,20", f"vlan {wanted}"),
                )
                lines = [x for c in plan["changes"] for x in c["lines"] if "allowed" in x]
                if hand == "20":  # its only VLAN goes
                    sent = ["none"]
                self.assertEqual(lines, [f"switchport trunk allowed vlan {x}" for x in sent])

    def test_an_access_port_that_became_a_trunk_is_one_change(self):
        access = "   switchport access vlan 10\n"
        trunk = "   switchport trunk allowed vlan 10,30\n   switchport mode trunk\n"
        with self.assertRaisesRegex(ValueError, "changed on the switch and in NetBox.*Ethernet2"):
            self.plan(
                RUNNING.replace(access, trunk), RUNNING.replace("access vlan 10", "access vlan 20")
            )
        plan = self.plan(RUNNING, RUNNING.replace(access, trunk))
        self.assertEqual(
            plan["changes"][-1]["lines"],
            [
                "no switchport access vlan 10",
                "switchport trunk allowed vlan 10,30",
                "switchport mode trunk",
            ],
        )

    def test_a_vlan_removed_by_hand_comes_back_only_when_a_port_needs_it(self):
        gone = RUNNING.replace("vlan 20\n   name servers\n", "")
        plan = self.plan(gone, RUNNING)
        self.assertEqual((plan["changes"], plan["left"]), ([], ["vlan 20: only in NetBox"]))
        plan = self.plan(gone, RUNNING.replace("access vlan 10", "access vlan 20"))
        self.assertEqual(
            sections.render(plan["changes"]).splitlines()[:2], ["vlan 20", "   name servers"]
        )

    def test_a_vlan_a_port_was_moved_to_by_hand_is_not_removed(self):
        hand = RUNNING.replace("access vlan 10", "access vlan 20")
        intended = RUNNING.replace("vlan 20\n   name servers\n", "").replace("vlan 10,20", "vlan 10")
        with self.assertRaisesRegex(
            ValueError, "VLAN 20 is still used by Ethernet2, changed on the switch"
        ):
            self.plan(hand, intended)

    def test_differences_from_before_the_first_look_are_never_sent(self):
        first = sections.settle("eos", STANDARD, self.HAND, RUNNING, "")
        plan = sections.plan("eos", STANDARD, self.HAND, RUNNING, first)
        self.assertEqual(plan["changes"], [])
        with self.assertRaisesRegex(ValueError, "has not compared this switch"):
            sections.plan("eos", STANDARD, self.HAND, RUNNING, "")

    def test_after_a_push_netbox_can_go_back_to_what_it_said_before(self):
        new = RUNNING.replace("users access port", "users port")
        before = agreed(RUNNING)
        self.assertEqual(
            sections.settle("eos", STANDARD, RUNNING, new, before), before, "still to be sent"
        )
        after = sections.settle("eos", STANDARD, new, new, before)
        plan = sections.plan("eos", STANDARD, new, RUNNING, after)
        self.assertEqual(plan["changes"][0]["lines"], ["description users access port"])

    def test_a_change_somebody_accepted_is_the_new_start(self):
        after = sections.settle("eos", STANDARD, self.HAND, self.HAND, agreed(RUNNING))
        next_one = self.HAND.replace("room 12", "room 14")
        plan = sections.plan("eos", STANDARD, self.HAND, next_one, after)
        self.assertEqual(plan["changes"][0]["lines"], ["description moved to room 14"])

    def test_only_what_one_branch_changed_the_rest_waits(self):
        intended = (
            RUNNING.replace("users access port", "users port")
            .replace("interface Ethernet4\n", "interface Ethernet4\n   description new\n")
            .replace("!\nvlan 20\n", "!\nvlan 15\n!\nvlan 20\n")
        )
        plan = self.plan(RUNNING, intended, scope={"interface Ethernet4"})
        self.assertEqual(sections.render(plan["changes"]), "interface Ethernet4\n   description new\n")
        self.assertEqual(plan["waiting"], ["vlan 15", "interface Ethernet2"])
        self.assertEqual(len(self.plan(RUNNING, intended)["changes"]), 3)
        needs = intended.replace("access vlan 10", "access vlan 15")
        plan = self.plan(RUNNING, needs, scope={"interface Ethernet2"})
        self.assertEqual(plan["changes"][0], {"parents": [], "lines": ["vlan 15"]}, "the port needs it")

    def test_a_chosen_block_adds_and_leaves_what_the_switch_has_differently(self):
        both = "ntp server 10.0.0.1\n"
        want = "ntp server 10.0.0.1\nntp server 10.0.0.2\nsnmp-server contact noc\n"
        have = "ntp server 10.0.0.1 prefer\nntp server 10.9.9.9\nsnmp-server contact old desk\n"
        found = self.plan(RUNNING + have, RUNNING + want, RUNNING + both, names=["ntp", "snmp"])
        self.assertEqual(sections.render(found["changes"]), "ntp server 10.0.0.2\n")
        self.assertEqual(
            found["left"],
            [
                "the switch has snmp-server contact old desk, NetBox snmp-server contact noc",
                "the switch has ntp server 10.0.0.1 prefer, NetBox ntp server 10.0.0.1",
                "ntp server 10.9.9.9: only on the switch",
            ],
        )
        exact = self.plan(
            RUNNING + have, RUNNING + want, RUNNING + both, names=["ntp", "snmp"], exact=True
        )
        self.assertEqual(exact["left"], [])
        self.assertEqual(
            sections.render(exact["changes"]).splitlines(),
            [
                "no ntp server 10.0.0.1 prefer",
                "snmp-server contact noc",
                "ntp server 10.0.0.1",
                "ntp server 10.0.0.2",
                "no ntp server 10.9.9.9",
            ],
        )

    def test_two_lines_about_the_same_server_are_two_values(self):
        udp, tcp = (
            "logging host 10.0.0.1 514 protocol udp\n",
            "logging host 10.0.0.1 1514 protocol tcp\n",
        )
        for have, want in ((udp + tcp, tcp + udp), (tcp + udp, udp + tcp)):
            plan = self.plan(RUNNING + have, RUNNING + want, names=["logging"])
            self.assertEqual((plan["changes"], plan["left"]), ([], []))
        plan = self.plan(RUNNING + udp, RUNNING + udp + tcp, names=["logging"])
        self.assertEqual(sections.render(plan["changes"]), tcp)

    def test_no_password_reaches_what_netbox_keeps_or_a_note(self):
        have = "snmp-server community hush-1 ro\ntacacs-server host 10.0.0.4 key 7 0822455D0A16\n"
        want = "tacacs-server host 10.0.0.4 key <secret tacacs>\n"
        rules = STANDARD | {
            "blocks": STANDARD["blocks"]
            | {"snmp": STANDARD["blocks"]["snmp"] | {"owns": "^snmp-server "}}
        }
        kept = sections.settle("eos", rules, RUNNING + have, RUNNING + have, "")
        self.assertIn("tacacs-server host 10.0.0.4 key <secret hidden>\n", kept)
        self.assertIn("snmp-server community <secret hidden> ro\n", kept)
        plan = self.plan(RUNNING + have, RUNNING + want, rules=rules, names=["snmp", "aaa"])
        self.assertEqual(plan["left"], ["snmp-server community <secret hidden> ro: only on the switch"])
        for word in ("hush-1", "0822455D0A16"):
            self.assertNotIn(word, kept)

    def test_every_kind_of_password_is_hidden_and_a_key_number_is_not(self):
        for line, shown in (
            ("ntp authentication-key 1 md5 0822455D0A16 7", "ntp authentication-key 1 md5 {} 7"),
            ("ntp authentication-key 10 md5 7 0822455D0A16", "ntp authentication-key 10 md5 7 {}"),
            (" ip ospf message-digest-key 1 md5 7 0822455D", " ip ospf message-digest-key 1 md5 7 {}"),
            (" standby 1 authentication text hush", " standby 1 authentication text {}"),
            (
                " standby 1 authentication md5 key-string hush 1",
                " standby 1 authentication md5 key-string {}",
            ),
            ("username a privilege 15 secret 9 $9$hush", "username a privilege 15 secret {}"),
            ("radius-server key 8a $1c$hush==", "radius-server key {}"),
            ("ntp server 10.0.0.1 key 5 prefer", None),
            ("ntp trusted-key 5", None),
        ):
            with self.subTest(line):
                shown = (shown or line).format("<secret hidden>")
                self.assertEqual(sections.masked(line), shown)
                self.assertEqual(sections.masked(shown), shown)
        keys = [f"ntp server 10.0.0.1 key {n}\n" for n in (5, 6)]
        found = self.plan(*(RUNNING + key for key in keys), names=["ntp"], exact=True)
        self.assertEqual(sections.render(found["changes"]).splitlines()[-1], keys[1].strip())

    def test_every_mix_of_changes_ends_where_both_sides_can_live_with_it(self):
        """Random changes on both sides: nothing changed by hand is touched, the push ends, and doing it twice sends nothing."""
        questions = sent = 0
        for seed, both, have, want in mixes(400):
            with self.subTest(seed):
                before = agreed(both)
                try:
                    plan = sections.plan("eos", STANDARD, have, want, before)
                except ValueError as error:
                    self.assertRegex(str(error), "changed on the switch and in NetBox")
                    questions += 1
                    continue
                sent += bool(plan["changes"])
                found = sections.compare("eos", STANDARD, have, want, before)
                after = sections.text(found["target"])
                was, now, new, old = map(by_head, (have, after, want, both))
                for head in was:
                    if new[head] == old[head]:
                        self.assertEqual(now[head], was[head], "NetBox did not change it, so it stays")
                    if was[head] == old[head]:
                        self.assertEqual(now[head], new[head], "only NetBox changed it, so it is sent")
                settled = sections.settle("eos", STANDARD, after, want, before)
                again = sections.plan("eos", STANDARD, after, want, settled)
                self.assertEqual(again["changes"], [], "a second push has nothing to send")
                self.assertEqual(again["left"], plan["left"])
        self.assertGreater(questions, 20)
        self.assertGreater(sent, 100)

    def notes(self, have, want, both, *states):
        found = sections.compare("eos", STANDARD, have, want, both)["notes"]
        return [note for note in found if note["state"] in states]

    def test_accepting_takes_what_was_changed_on_the_switch_and_nothing_else(self):
        accepted = kept = 0
        for seed, both, have, want in mixes(400):
            before = agreed(both)
            drift = self.notes(have, want, before, "switch", "both")
            if not drift:
                continue
            with self.subTest(seed):
                # One of the ports that differ; the others are somebody else's business.
                head = sorted({note["on"] for note in drift})[seed % len({n["on"] for n in drift})]
                found = sections.accept("eos", STANDARD, have, want, before, {head})
                name = head.removeprefix("interface ")
                for other in found["was"]["ports"].keys() - {name}:
                    self.assertEqual(found["says"]["ports"][other], found["was"]["ports"][other])
                now = from_values(found["says"])
                after = sections.settle("eos", STANDARD, have, now, before)
                left = self.notes(have, now, after, "switch", "both")
                self.assertEqual(left, [note for note in drift if note["on"] != head])
                was, switch, new, old = map(by_head, (want, have, now, both))
                listed = [
                    next(
                        (set(sections.vlan_ids(x.split()[-1])) for x in side[head] if "allowed" in x),
                        None,
                    )
                    for side in (was, switch, new, old)
                ]
                third = {x.strip() for x in new[head] - was[head] - switch[head]}
                if None in listed:
                    self.assertEqual(third, set(), "one side's value or the other's")
                else:  # each VLAN of a trunk for itself
                    self.assertEqual({x for x in third if "allowed" not in x}, set())
                    ours, theirs, now_listed, before_listed = listed
                    self.assertEqual(
                        now_listed, (ours | (theirs - before_listed)) - (before_listed - theirs)
                    )
                if was[head] == old[head]:
                    self.assertEqual(new[head], switch[head], "NetBox had not changed it")
                waiting = self.notes(have, now, after, "netbox")
                kept += any(note["on"] == head for note in waiting)
                accepted += 1
        self.assertGreater(accepted, 200)
        self.assertGreater(kept, 20, "what NetBox changed on the same port still waits for its push")

    def test_choosing_netbox_answers_the_question_and_sends_nothing_else(self):
        answered = 0
        for seed, both, have, want in mixes(400):
            before = agreed(both)
            asked = {note["on"] for note in self.notes(have, want, before, "both")}
            if not asked:
                continue
            with self.subTest(seed):
                chosen = [
                    n for n in self.notes(have, want, before, "switch", "both") if n["on"] in asked
                ]
                chosen = [note for note in chosen if sections.may_send(note)]
                stays = [n for n in self.notes(have, want, before, "switch") if n not in chosen]
                after = sections.settle("eos", STANDARD, have, want, before, send=asked)
                self.assertEqual(self.notes(have, want, after, "both"), [])
                self.assertEqual(self.notes(have, want, after, "switch"), stays)
                sections.plan("eos", STANDARD, have, want, after)
                self.assertEqual(
                    sections.settle("eos", STANDARD, have, want, before, send={"interface Ethernet9"}),
                    sections.settle("eos", STANDARD, have, want, before),
                )
                answered += 1
        self.assertGreater(answered, 20)

    def test_a_description_only_netbox_has_may_be_sent_and_nothing_else_only_netbox_has(self):
        """An operator wrote descriptions into NetBox before anything was compared: the switch lost nothing by them."""
        head = "interface Ethernet4"
        want = RUNNING.replace(f"{head}\n", f"{head}\n   description desk\n   shutdown\n")
        first = sections.settle("eos", STANDARD, RUNNING, want, "")
        notes = self.notes(RUNNING, want, first, "switch")
        self.assertEqual([sections.may_send(note) for note in notes], [True, False])
        chosen = sections.settle("eos", STANDARD, RUNNING, want, first, send={head})
        plan = sections.plan("eos", STANDARD, RUNNING, want, chosen)
        self.assertEqual(sections.render(plan["changes"]), f"{head}\n   description desk\n")
        self.assertEqual(len(plan["left"]), 1, "nobody switches a port off by choosing a description")
        # A description somebody wrote on the switch is never in question.
        other = RUNNING.replace(f"{head}\n", f"{head}\n   description by hand\n")
        kept = sections.settle(
            "eos", STANDARD, other, want, sections.settle("eos", STANDARD, other, want, ""), send={head}
        )
        self.assertEqual(sections.plan("eos", STANDARD, other, want, kept)["changes"], [])

    def test_an_older_netbox_sends_nothing_by_itself(self):
        """After a restore NetBox has older values and an older memory of what both had the same."""
        newer = RUNNING.replace("users access port", "users port").replace("vlan 10,20", "vlan 10")
        plan = sections.plan("eos", STANDARD, newer, RUNNING, agreed(RUNNING))
        self.assertEqual((plan["changes"], len(plan["left"])), ([], 2))

    def back(self, have, says, older, both):
        """What both had the same after NetBox went back from `says` to `older`, and the next look at the switch."""
        text = sections.taken_back("eos", STANDARD, both, says, older)
        return sections.settle("eos", STANDARD, have, older, text)

    def test_taking_an_acceptance_back_does_not_bring_the_old_configuration(self):
        for seed, both, have, want in mixes(200):
            before = agreed(both)
            drift = {note["on"] for note in self.notes(have, want, before, "switch", "both")}
            with self.subTest(seed):
                now = from_values(sections.accept("eos", STANDARD, have, want, before, drift)["says"])
                back = self.back(have, now, want, sections.settle("eos", STANDARD, have, now, before))
                still = self.notes(have, now, before, "netbox", "both")
                for note in self.notes(have, want, back, "netbox", "both"):
                    self.assertIn(note["on"], {n["on"] for n in still}, "it waited for a push before")
                self.assertLessEqual(
                    drift - {note["on"] for note in still},
                    {note["on"] for note in self.notes(have, want, back, "switch")},
                )

    def test_going_back_sends_nothing_and_stops_nothing_that_waits(self):
        """Whatever the switch, NetBox and the older NetBox say: a merge that is undone is no reason to send a line."""

        def vlans(lines):
            return {
                v for line in lines if "allowed" in line for v in sections.vlan_ids(line.split()[-1])
            }

        waited = 0
        for (seed, both, have, want), (_, _, _, older) in zip(
            mixes(400), mixes(400, 1000), strict=True
        ):
            if seed % 4:  # as when the branch was about one port
                one = f"interface Ethernet{seed % 4}\n"
                rest = [re.split("(?=^interface )", text, flags=re.M) for text in (want, older)]
                blocks = zip(*rest, strict=True)
                older = "".join(new if new.startswith(one) else block for block, new in blocks)
            with self.subTest(seed):
                before = sections.settle("eos", STANDARD, have, want, agreed(both))
                back = self.back(have, want, older, before)
                then, now = (
                    by_head(sections.text(sections.compare("eos", STANDARD, have, *side)["target"]))
                    for side in ((want, before), (older, back))
                )
                was, says, old = map(by_head, (have, want, older))
                for head, lines in now.items():
                    new = {line for line in lines - was[head] if "allowed" not in line}
                    self.assertLessEqual(new, then[head], "only what waited before")
                    self.assertLessEqual(
                        vlans(lines) - vlans(was[head]), vlans(then[head]) - vlans(was[head])
                    )
                    for word in ("description", "shutdown"):
                        same = [
                            {line for line in side[head] if word in line} for side in (says, old, then)
                        ]
                        if same[0] == same[1] and same[2] != {x for x in was[head] if word in x}:
                            self.assertLessEqual(same[2], lines, "that goes on waiting")
                            waited += 1
        self.assertGreater(waited, 50)

    def test_going_back_also_counts_for_what_only_follows_from_it(self):
        """Somebody undoes the merge that made VLAN 40, and a port another branch put into it loses it in NetBox."""
        port = "interface Ethernet4\n"
        old = RUNNING
        made = old.replace("vlan 20\n", "vlan 40\n   name labs\n!\nvlan 20\n").replace(
            "allowed vlan 10,20", "allowed vlan 10,20,40"
        )
        used = made.replace(port, port + "   switchport access vlan 40\n")
        after = old.replace(port, port + "   switchport mode access\n")
        for on_it in (used, made, old):  # both pushed, one, none
            back = self.back(
                on_it, used, after, sections.settle("eos", STANDARD, on_it, used, agreed(old))
            )
            self.assertEqual(self.notes(on_it, after, back, "netbox", "both"), [])
        # What a third branch changed meanwhile and nobody has pushed yet is not lost by it.
        third = {"description desk": f"{port}   description desk\n", "vlan 30": port}
        more = [
            side.replace(port, third["description desk"]).replace(
                "allowed vlan 10,20", "allowed vlan 10,20,30"
            )
            for side in (used, after)
        ]
        back = self.back(used, *more, sections.settle("eos", STANDARD, used, used, agreed(old)))
        plan = sections.plan("eos", STANDARD, used, more[1], back)
        self.assertEqual(
            [line for change in plan["changes"] for line in change["lines"]],
            ["switchport trunk allowed vlan add 30", "description desk"],
        )

    def test_going_back_to_another_port_template(self):
        port = "interface GigabitEthernet1/0/2\n"
        lines = {"edge": " spanning-tree portfast\n", "other": " spanning-tree guard root\n", None: ""}
        plain = f"hostname access-1\nvlan 10\n name users\n{port}"

        def says(name):
            return plain + (f" ! port template {name}\n" if name else "") + lines[name]

        for was in lines:
            for older in lines:
                for there in lines:
                    with self.subTest(was=was, older=older, there=there):
                        have = plain + lines[there]
                        both = sections.settle("ios", self.IOS, have, says(was), "")
                        back = sections.taken_back("ios", self.IOS, both, says(was), says(older))
                        back = sections.settle("ios", self.IOS, have, says(older), back)
                        notes = sections.compare("ios", self.IOS, have, says(older), back)["notes"]
                        self.assertEqual({note["state"] for note in notes} - {"switch"}, set())
                        self.assertEqual(sections.templated(back), sections.templated(says(older)))

    def test_what_two_configurations_say_differently(self):
        other = RUNNING.replace("vlan 20\n   name servers\n", "vlan 30\n").replace(
            "description users access port", "description x"
        )
        found = {"vlan 20", "vlan 30", "interface Ethernet2"}
        self.assertEqual(sections.differing(STANDARD, RUNNING, other), found)
        self.assertEqual(
            sections.differing(STANDARD, RUNNING, RUNNING + "ntp server 10.0.0.1\n"), set()
        )

    def test_what_was_accepted_is_no_order_when_the_switch_changed_again(self):
        """Merging it later must not send what the engineer took back or typed since."""
        hand = self.HAND.replace("allowed vlan 10,20", "allowed vlan 10,20,30").replace(
            "vlan 20\n   name servers\n", "vlan 20\n   name servers\n!\nvlan 30\n   name guests\n"
        )
        heads = sections.differing(STANDARD, RUNNING, hand)
        was, now = (sections.rendered_blocks(text, heads) for text in (RUNNING, hand))
        blocks = {head: [was[head], now[head]] for head in heads}
        self.assertEqual(blocks.keys(), {"vlan 30", "interface Ethernet2", "interface Ethernet3"})
        both = sections.accepted("eos", STANDARD, agreed(RUNNING), blocks)
        for have in (
            hand,
            RUNNING,
            hand.replace("room 12", "room 13"),
            hand.replace("switchport access vlan 10", "switchport access vlan 20"),
            hand.replace("vlan 30\n   name guests\n", ""),
        ):
            with self.subTest(have):
                now = sections.settle("eos", STANDARD, have, hand, both)
                self.assertEqual(sections.plan("eos", STANDARD, have, hand, now)["changes"], [])
        # What somebody adds to that branch afterwards is meant for the switch.
        more = hand.replace("interface Ethernet4\n", "interface Ethernet4\n   description new\n")
        now = sections.settle("eos", STANDARD, hand, more, both)
        self.assertEqual(
            sections.plan("eos", STANDARD, hand, more, now)["changes"],
            [{"parents": ["interface Ethernet4"], "lines": ["description new"]}],
        )

    def test_a_question_about_a_mode_stays_until_somebody_answers_it(self):
        """A trunk with every VLAN by hand, one with only VLAN 10 in NetBox: a second look must not decide that."""
        port = "interface Ethernet2\n   description users access port\n   switchport access vlan 10\n"
        have = RUNNING.replace(port, port + "   switchport mode trunk\n")
        want = RUNNING.replace(
            port, port.replace("access vlan 10", "trunk allowed vlan 10\n   switchport mode trunk")
        )
        self.assertNotEqual(have, want)
        both = agreed(RUNNING)
        for look in range(3):
            with self.subTest(look=look):
                with self.assertRaisesRegex(ValueError, "changed on the switch and in NetBox"):
                    sections.plan("eos", STANDARD, have, want, both)
                both = sections.settle("eos", STANDARD, have, want, both)

    def test_a_port_that_comes_back_to_netbox_is_new_to_it(self):
        gone = RUNNING.replace(
            "interface Ethernet2\n   description users access port\n   switchport access vlan 10\n"
            "   spanning-tree portfast\n",
            "",
        )
        empty = gone + "interface Ethernet2\n"
        after = sections.settle("eos", STANDARD, RUNNING, gone, agreed(RUNNING))
        after = sections.settle("eos", STANDARD, RUNNING, empty, after)
        plan = sections.plan("eos", STANDARD, RUNNING, empty, after)
        self.assertEqual(plan["changes"], [])
        self.assertTrue(plan["left"])

    def test_a_first_port_template_takes_over_only_what_was_there(self):
        port, name = "interface GigabitEthernet1/0/2\n", "GigabitEthernet1/0/2"
        plain = f"hostname access-1\narchive\n path flash:a\nvtp mode transparent\nvlan 10\n name users\n{port}"
        old, new = " spanning-tree portfast\n", " spanning-tree bpduguard enable\n"
        says = f"{plain} ! port template edge\n{new}"
        both = sections.settle("ios", self.IOS, plain + old, plain, "")
        both = sections.first_template(both, plain, says, {name: [old.strip()]})
        now = sections.settle("ios", self.IOS, plain + old, says, both)
        sent = sections.render(sections.plan("ios", self.IOS, plain + old, says, now)["changes"])
        self.assertIn("spanning-tree bpduguard enable", sent)
        typed = plain + old + " spanning-tree guard root\n"
        now = sections.settle("ios", self.IOS, typed, says, both)
        with self.assertRaisesRegex(ValueError, "changed on the switch and in NetBox"):
            sections.plan("ios", self.IOS, typed, says, now)
        # Once it is there, the switch and NetBox have the template the same.
        now = sections.settle("ios", self.IOS, plain + new, says, now)
        self.assertEqual(sections.plan("ios", self.IOS, plain + new, says, now)["changes"], [])
        self.assertEqual(sections.templated(now), {port.strip(): "edge"})

    def test_a_vlan_only_another_switch_has_is_no_difference(self):
        says = RUNNING.replace("!\nvlan 20\n", "!\nvlan 15\n   name printers\n!\nvlan 20\n")
        says += "! found on switches: vlan 15\n"
        plan = self.plan(RUNNING, says)
        self.assertEqual((plan["changes"], plan["left"]), ([], []))
        moved = says.replace("switchport access vlan 10", "switchport access vlan 15")
        sent = sections.render(self.plan(RUNNING, moved)["changes"])
        self.assertIn("vlan 15\n   name printers\n", sent, "a port needs it now")

    def test_what_does_not_count_for_a_port_stays_and_is_no_difference(self):
        """An access VLAN on a trunk, trunk lines on an access port: accepted or not, a push leaves them."""
        head = "hostname access-1\narchive\n path flash:a\nvtp mode transparent\nvlan 10\n name users\nvlan 20\n name b\n"
        port = "interface GigabitEthernet1/0/2\n"
        access = " switchport access vlan 10\n switchport mode access\n"
        trunk = " switchport trunk allowed vlan 10,20\n switchport mode trunk\n"
        for counts, more in (
            (trunk, " switchport access vlan 20\n"),
            (access, " switchport trunk allowed vlan 10\n"),
            (access, " switchport trunk native vlan 20\n"),
        ):
            with self.subTest(counts=counts, more=more):
                have, says = head + port + more + counts, head + port + counts
                plan = self.plan(have, says, says, "ios", self.IOS)
                self.assertEqual((plan["changes"], plan["left"]), ([], []))
                named = says.replace(port, port + " description desk\n")
                sent = sections.render(self.plan(have, named, says, "ios", self.IOS)["changes"])
                self.assertEqual(sent, port + "   description desk\n")

    def test_a_mode_netbox_has_no_word_for(self):
        head = "hostname access-1\narchive\n path flash:a\nvtp mode transparent\nvlan 10\n name users\n"
        port = "interface GigabitEthernet1/0/2\n"
        for mode in ("dynamic desirable", "dot1q-tunnel"):
            with self.subTest(mode):
                have = f"{head}{port} switchport access vlan 10\n switchport mode {mode}\n"
                found = sections.parse("ios", sections.owned(have, self.IOS, self.IOS["push"]))
                value = found["ports"]["GigabitEthernet1/0/2"]
                self.assertEqual((value["mode"], value["untagged"], value["tagged"]), (None, None, []))
                self.assertEqual(found["dynamic"], ["GigabitEthernet1/0/2"])
                plan = self.plan(have, head + port, have, "ios", self.IOS)
                self.assertEqual((plan["changes"], plan["left"]), ([], []))

    def test_a_vlan_without_a_name_keeps_having_none(self):
        have = RUNNING.replace("vlan 20\n   name servers\n", "vlan 20\n")
        first = sections.settle("eos", STANDARD, have, RUNNING, "")
        plan = sections.plan("eos", STANDARD, have, RUNNING, first)
        self.assertEqual((plan["changes"], len(plan["left"])), ([], 1))
        same = RUNNING.replace("name servers", "name VLAN0020")
        self.assertEqual(self.plan(have, same)["left"], [])

    def test_accepting_vlans_and_ports_netbox_does_not_have(self):
        have = RUNNING.replace("vlan 20\n   name servers\n", "vlan 30\n   name lab\n").replace(
            "access vlan 10", "access vlan 30"
        )
        have += "interface Ethernet5\n   description new card\n"
        everything = {"vlan 20", "vlan 30", "interface Ethernet2", "interface Ethernet5"}
        says = sections.accept("eos", STANDARD, have, RUNNING, agreed(RUNNING), everything)["says"]
        self.assertEqual(says["vlans"], {10: "users", 30: "lab"})
        self.assertEqual(says["ports"]["Ethernet2"]["untagged"], 30)
        self.assertEqual(says["ports"]["Ethernet5"]["description"], "new card")
        one = sections.accept("eos", STANDARD, have, RUNNING, agreed(RUNNING), {"interface Ethernet2"})
        self.assertEqual(
            one["says"]["vlans"], {10: "users", 20: "servers", 30: "lab"}, "the port needs it"
        )
        self.assertNotIn("Ethernet5", one["says"]["ports"])

    def test_accepting_other_lines_than_the_port_template(self):
        """The switch's lines are told, so that NetBox finds their template or says nothing about them any more."""
        port = "interface GigabitEthernet1/0/2\n"
        edge = " spanning-tree portfast\n spanning-tree bpduguard enable\n"
        plain = f"hostname access-1\nvlan 10\n name users\n{port}"
        assigned = f"{plain} ! port template edge\n{edge}"
        now = f"{plain} spanning-tree portfast\n"
        rules, name = self.IOS, port.split()[1]

        def accept(have, want, both):
            found = sections.accept("ios", rules, have, want, both, {port.strip()})
            return [found[side]["ports"][name]["lines"] for side in ("was", "says")]

        lines = [line.strip() for line in sorted(edge.splitlines())]
        both = sections.settle("ios", rules, plain + edge, assigned, "")
        self.assertEqual(accept(now, assigned, both), [lines, ["spanning-tree portfast"]])
        # The template is new in NetBox and still to be sent: accepting something else on the port keeps it.
        both = sections.settle("ios", rules, plain, plain, "")
        self.assertEqual(accept(now, assigned, both), [lines, lines])


def mixes(count, first=0):
    """(seed, what both had, the switch, NetBox) with random changes on both sides."""
    start = {
        "vlans": [10, 20, 30, 40],
        "ports": {
            f"Ethernet{n}": {
                "description": "a",
                "mode": mode,
                "access": 10,
                "tagged": [10, 20],
                "down": False,
            }
            for n, mode in enumerate(("access", "trunk", None), 1)
        },
    }

    def changed(state, dice):
        state = json.loads(json.dumps(state))
        for _ in range(dice.randint(1, 4)):
            one = state["ports"][dice.choice(sorted(state["ports"]))]
            field = dice.choice(["description", "mode", "access", "tagged", "down"])
            one[field] = {
                "description": dice.choice(["", "a", "b", "c"]),
                "mode": dice.choice([None, "access", "trunk"]),
                "access": dice.choice([10, 20]),
                "tagged": sorted(dice.sample([10, 20, 30, 40], dice.randint(1, 4))),
                "down": dice.random() < 0.5,
            }[field]
        return state

    for seed in range(first, first + count):
        dice = random.Random(seed)
        yield seed, config(start), config(changed(start, dice)), config(changed(start, dice))


def config(state):
    lines = [line for vid in sorted(state["vlans"]) for line in (f"vlan {vid}", f"   name v{vid}")]
    for name, value in sorted(state["ports"].items()):
        lines.append(f"interface {name}")
        lines += [f"   description {value['description']}"] if value["description"] else []
        if value["mode"] == "access":
            lines.append(f"   switchport access vlan {value['access']}")
        elif value["mode"] == "trunk":
            listed = sections.vlan_list(value["tagged"])
            lines += [f"   switchport trunk allowed vlan {listed}", "   switchport mode trunk"]
        lines += ["   shutdown"] if value["down"] else []
    return "".join(line + "\n" for line in lines)


def from_values(found):
    """What NetBox renders once it says these values (sections.accept)."""
    modes = {"access": "access", "tagged": "trunk", None: None}
    ports = {
        name: {
            "description": value["description"],
            "mode": modes[value["mode"]],
            "access": value["untagged"],
            "tagged": value["tagged"],
            "down": not value["enabled"],
        }
        for name, value in found["ports"].items()
    }
    return config({"vlans": list(found["vlans"]), "ports": ports})


def by_head(text):
    """{first line of a port or VLAN: its owned lines}"""
    return {block[0]: set(block[1:]) for block in sections.heads(owned_text(text).splitlines())}


@patch.dict(os.environ, {"NETOPS_STANDARDS_DIR": str(ROOT / "tests/example/standards")})
class PushGate(unittest.TestCase):
    INTENDED = RUNNING.replace("users access port", "users port")

    def setUp(self):
        reviewed_window(self)

    def gate(
        self, running=RUNNING, intended=INTENDED, approval=None, both=RUNNING, scope=None, **kwargs
    ):
        raw = {"info": EOS_INFO, "config": running + "end\n"}
        return intent.push(LEAF, raw, approval, render=netbox(intended, both, scope), **kwargs)

    @patch("netops.backup.save", return_value="a" * 40)
    def test_without_a_reviewed_window_a_plan_is_only_a_preview(self, save):
        other = yaml.safe_load(intent.WINDOWS.read_text())[0] | {"device": "leaf-02"}
        for windows in ([], [other], None):
            with self.subTest(windows=windows):
                intent.WINDOWS.write_text(yaml.safe_dump(windows))
                if windows is None:
                    intent.WINDOWS.unlink()
                plan = self.gate()
                self.assertNotIn("window", plan["plan"])
                with self.assertRaisesRegex(Refused, "no reviewed change window"):
                    self.gate(approval=plan["sha256"])
        save.assert_not_called()

    @patch("netops.backup.save", return_value="a" * 40)
    def test_example_values_are_planned_but_never_sent(self, save):
        for block, line in (
            ("ntp", "ntp server 192.0.2.10"),
            ("ntp", "ntp server 198.51.100.7"),
            ("ntp", "ntp server 203.0.113.7"),
            ("ntp", "ntp server 2001:DB8::10"),
            ("ntp", "ntp server 3fff::10"),
            ("ntp", "ntp server ntp.example.internal"),
            ("logging", "logging host syslog.example.com"),
            ("snmp", "snmp-server contact network-lab"),
        ):
            intended = f"{RUNNING}{line}\n"
            with self.subTest(line):
                plan = self.gate(intended=intended, blocks=[block])
                self.assertEqual(plan["send"], line + "\n")
                with self.assertRaisesRegex(Refused, "example value"):
                    self.gate(intended=intended, blocks=[block], approval=plan["sha256"])
        save.assert_not_called()

    def test_window_limits_apply_before_the_first_switch_is_sent(self):
        window = yaml.safe_load(intent.WINDOWS.read_text())[0]
        intended = RUNNING + "ntp server 10.1.0.1\nntp server 10.1.0.2\n"

        def plan(**limits):
            intent.WINDOWS.write_text(yaml.safe_dump([window | limits]))
            return self.gate(intended=intended, blocks=["ntp"])

        with self.assertRaisesRegex(Refused, "exceeds the reviewed limits"):
            plan(max_commands=1)
        self.assertIn("10.1.0.2", plan(max_commands=2)["send"])
        for bad in (True, -1, 501, "20"):
            with self.subTest(bad=bad), self.assertRaisesRegex(Refused, "whole number"):
                plan(max_commands=bad)
        plan(max_removals=0)
        with self.assertRaisesRegex(Refused, "2 removals"):
            self.gate(running=intended, intended=RUNNING, both=intended, blocks=["ntp"])

    def test_removing_a_syslog_receiver_needs_review_even_below_the_limit(self):
        running = RUNNING + "logging host 10.1.2.3\n"
        with self.assertRaisesRegex(Refused, "logging destination"):
            self.gate(running=running, intended=RUNNING, both=running, blocks=["logging"])

    @patch("netops.backup.save", return_value="a" * 40)
    def test_real_values_are_sent_and_example_values_may_be_removed(self, save):
        running = RUNNING + "ntp server 192.0.2.10\n"
        real = "ntp server 192.0.20.1\nntp server 10.192.0.2\nntp server time.examples.net\n"
        change = {"running": running, "intended": RUNNING + real, "both": running, "blocks": ["ntp"]}
        plan = self.gate(**change)
        pushed = self.gate(**change, approval=plan["sha256"])
        self.assertIn("no ntp server 192.0.2.10", pushed["write"]["commands"])

    @patch("netops.backup.save", return_value="a" * 40)
    def test_reviewed_window_binds_ticket_serial_and_time_without_blocking_verification(self, save):
        with tempfile.TemporaryDirectory() as folder, patch.object(intent, "datetime") as clock:
            path = Path(folder) / "intent-windows.yml"
            self.enterContext(patch.object(intent, "WINDOWS", path))
            row = {
                "device": LEAF.name,
                "serial": "LAB1004",
                "owner": "network-team",
                "ticket": "CHG-4100",
                "start": "2026-07-01T12:00:00+02:00",
                "end": "2026-07-01T11:00:00Z",
            }
            path.write_text(yaml.safe_dump([row]))
            clock.now.return_value = datetime(2026, 7, 1, 9, tzinfo=UTC)
            plan = self.gate()
            with self.assertRaisesRegex(Refused, "outside change window"):
                self.gate(approval=plan["sha256"])
            clock.now.return_value = datetime(2026, 7, 1, 10, tzinfo=UTC)
            path.write_text(yaml.safe_dump([row | {"ticket": "CHG-4101"}]))
            with self.assertRaisesRegex(Refused, "plan again"):
                self.gate(approval=plan["sha256"])
            for invalid in (
                [row, row],
                [row | {"serial": "other"}],
                [row | {"end": "2026-07-01"}],
                [row | {"failure_domain": " core"}],
                [row | {"stop_owner": ""}],
                [row | {"site": "hq"}],
            ):
                path.write_text(yaml.safe_dump(invalid))
                with self.assertRaises(Refused):
                    self.gate()
            save.assert_not_called()
            path.write_text(yaml.safe_dump([row]))
            self.assertTrue(self.gate(approval=plan["sha256"])["backup"])
            clock.now.return_value = datetime(2026, 7, 1, 11, tzinfo=UTC)
            with self.assertRaisesRegex(Refused, "outside change window"):
                self.gate(approval=plan["sha256"])
            self.assertEqual(
                self.gate(running=self.INTENDED, verify=True)["status"], "verified running config"
            )

    def windows_for(self, names, **changed):
        """One open window per name, each in its own failure domain.
        `changed`: {name: fields to replace; None drops one}."""
        rows = []
        for number, name in enumerate(names):
            row = {
                "device": name,
                "serial": "LAB1004" if name == LEAF.name else f"OTHER{number}",
                "owner": "network-team",
                "ticket": "CHG-1",
                "start": "2000-01-01T00:00:00Z",
                "end": "9999-01-01T00:00:00Z",
                "failure_domain": f"rack-{number}",
                "stop_owner": "j.doe",
            } | changed.get(name, {})
            rows.append({key: value for key, value in row.items() if value is not None})
        intent.WINDOWS.write_text(yaml.safe_dump(rows), encoding="utf-8")

    @patch("netops.backup.save", return_value="a" * 40)
    def test_a_batch_that_breaks_a_rule_is_planned_but_nothing_is_sent(self, save):
        pair = [LEAF.name, "leaf-02"]
        six = [LEAF.name, *(f"leaf-0{n}" for n in range(2, 7))]
        for why, names, listed, changed in (
            ("no change window for leaf-02", pair, [LEAF.name], {}),
            ("leaf-02 needs failure_domain ", pair, pair, {"leaf-02": {"failure_domain": None}}),
            ("leaf-01 needs stop_owner ", pair, pair, {LEAF.name: {"stop_owner": None}}),
            (
                "same failure domain",
                pair,
                pair,
                {LEAF.name: {"failure_domain": "Core"}, "leaf-02": {"failure_domain": "core"}},
            ),
            ("one stop owner", pair, pair, {"leaf-02": {"stop_owner": "a.n.other"}}),
            ("at most 5", six, six, {}),
        ):
            with self.subTest(why), patch.dict(os.environ, {"NETOPS_SWITCHES": ",".join(names)}):
                self.windows_for(listed, **changed)
                plan = self.gate()
                with self.assertRaisesRegex(Refused, why):
                    self.gate(approval=plan["sha256"])
        save.assert_not_called()

    @patch("netops.backup.save", return_value="a" * 40)
    def test_five_switches_in_five_domains_are_sent(self, save):
        names = [LEAF.name, *(f"leaf-0{n}" for n in range(2, 6))]
        self.windows_for(names)
        with patch.dict(os.environ, {"NETOPS_SWITCHES": ",".join(names)}):
            plan = self.gate()
            self.assertEqual(plan["plan"]["window"]["stop_owner"], "j.doe")
            self.assertTrue(self.gate(approval=plan["sha256"])["backup"])

    @patch("netops.backup.save", return_value="a" * 40)
    def test_one_switch_needs_no_failure_domain_even_when_named_twice(self, save):
        with patch.dict(os.environ, {"NETOPS_SWITCHES": f"{LEAF.name},{LEAF.name}"}):
            plan = self.gate()
            self.assertTrue(self.gate(approval=plan["sha256"])["backup"])

    @patch("netops.backup.save", return_value="a" * 40)
    def test_a_plan_is_bound_to_the_commit_of_code_and_settings(self, save):
        plan = self.gate()
        self.assertEqual(plan["plan"]["revision"], "b" * 40)
        with patch.object(intent, "_revision", return_value="c" * 40):
            self.assertNotEqual(self.gate()["sha256"], plan["sha256"])
            with self.assertRaisesRegex(Refused, "plan again"):
                self.gate(approval=plan["sha256"])
        with patch.object(intent, "_revision", return_value=None):
            unbound = self.gate()
            self.assertNotIn("revision", unbound["plan"])
            with self.assertRaisesRegex(Refused, "not one unchanged Git commit"):
                self.gate(approval=unbound["sha256"])
            self.assertEqual(
                self.gate(running=self.INTENDED, verify=True)["status"], "verified running config"
            )
        save.assert_not_called()

    def test_first_pass_names_only_the_reviewed_endpoint(self):
        found = intent.push(LEAF, None)
        self.assertEqual(found["target"], change.target(LEAF))

    @patch("netops.backup.save", return_value="a" * 40)
    def test_plan_push_and_read_back(self, save):
        plan = self.gate()
        self.assertFalse(plan["converged"])
        self.assertEqual(plan["send"], "interface Ethernet2\n   description users port\n")
        self.assertEqual(plan["rollback"], "interface Ethernet2\n   description users access port\n")
        self.assertIsNone(plan["backup"])
        save.assert_not_called()
        pushed = self.gate(approval=plan["sha256"])
        self.assertEqual(pushed["backup"], "a" * 40)
        self.assertEqual(pushed["write"]["changes"], plan["write"]["changes"])
        verified = self.gate(running=self.INTENDED, approval=plan["sha256"], verify=True)
        self.assertEqual(verified["status"], "verified running config")
        with self.assertRaisesRegex(Refused, "still differs"):
            self.gate(approval=plan["sha256"], verify=True)

    def test_only_the_lines_of_the_push_have_to_be_there_after_it(self):
        """A colleague's merge during the push is for the next one."""
        plan = self.gate()
        after = {
            "info": EOS_INFO,
            "config": self.INTENDED + "end\n",
            "planned": plan["write"]["changes"],
        }

        def check(netbox_says, both=RUNNING, **more):
            render = netbox(netbox_says, both, None)
            return intent.push(LEAF, after | more, plan["sha256"], render=render, verify=True)["status"]

        for later in (
            self.INTENDED.replace("to leaf-02", "to leaf-03"),
            self.INTENDED.replace("allowed vlan 10,20", "allowed vlan 10"),
            self.INTENDED.replace("users port", "users"),  # the same line once more
        ):
            self.assertNotEqual(later, self.INTENDED)
            self.assertEqual(check(later), "verified running config")
            with self.assertRaisesRegex(Refused, "still differs"):
                check(later, config=RUNNING + "end\n")
        both_changed = RUNNING.replace("to leaf-02", "to leaf-09")
        later = self.INTENDED.replace("to leaf-02", "to leaf-03")
        self.assertEqual(check(later, both_changed), "verified running config")
        with self.assertRaises(Refused):
            check(later, both_changed, config=RUNNING + "end\n")

    @patch("netops.backup.save", return_value="a" * 40)
    def test_a_push_refuses_when_the_switch_or_netbox_moved_since_the_plan(self, save):
        digest = self.gate()["sha256"]
        moved_switch = RUNNING.replace("allowed vlan 10,20", "allowed vlan 10")
        moved_netbox = self.INTENDED.replace("to leaf-02", "to leaf-03")
        for running, intended in ((moved_switch, self.INTENDED), (RUNNING, moved_netbox)):
            with (
                self.subTest(running=running == RUNNING),
                self.assertRaisesRegex(Refused, "plan again"),
            ):
                self.gate(running=running, intended=intended, approval=digest)
        save.assert_not_called()

    @patch("netops.backup.save", return_value="a" * 40)
    def test_a_password_nobody_stored_stops_the_push_before_anything_is_sent(self, save):
        intended = RUNNING + "tacacs-server host 10.0.0.40 key <secret tacacs>\n"
        plan = self.gate(intended=intended, blocks=["aaa"])
        self.assertEqual(plan["write"]["secrets"], ["tacacs"])
        for stored, why in (("{}", "no password stored for tacacs"), ('{"tacacs": "a b"}', "misread")):
            with (
                self.subTest(why),
                patch.dict(os.environ, {"TEMPLATE_SECRETS": stored}),
                self.assertRaisesRegex(Refused, why),
            ):
                self.gate(intended=intended, blocks=["aaa"], approval=plan["sha256"])
        save.assert_not_called()
        with patch.dict(os.environ, {"TEMPLATE_SECRETS": '{"tacacs": "Example-1"}'}):
            pushed = self.gate(intended=intended, blocks=["aaa"], approval=plan["sha256"])
        self.assertNotIn("Example-1", json.dumps(pushed))
        with self.assertRaisesRegex(Refused, "a template holds a password"):
            self.gate(intended=intended.replace("<secret tacacs>", "7 0822455D0A16"), blocks=["aaa"])

    def test_a_plan_lists_what_stays_as_somebody_made_it(self):
        intended = f"{RUNNING}ntp server 10.0.0.1\n"
        running = RUNNING + "".join(f"ntp server 10.0.1.{n}\n" for n in range(1, 31))
        plan = self.gate(running, intended, blocks=["ntp"])
        self.assertEqual(plan["send"], "ntp server 10.0.0.1\n")
        self.assertEqual(plan["left"][0], "ntp server 10.0.1.1: only on the switch")
        self.assertEqual(plan["left"][20:], ["and 10 more: NetOps > Changed on switches in NetBox"])
        plan = self.gate(scope=["interface Ethernet4"])
        self.assertTrue(plan["converged"])
        self.assertEqual(
            plan["left"], ["changed in NetBox too, not part of this change: interface Ethernet2"]
        )
        with self.assertRaisesRegex(Refused, "never put back"):
            self.gate(exact=True)

    def test_after_a_push_netbox_is_told_what_the_switch_has(self):
        """What both have the same now and where they still differ, with what NetBox knew: it refuses when somebody was faster."""
        sent = []

        class FakeNetBox:
            def __init__(self, token="NETBOX_TOKEN"):
                self.token = token

            def api(self, method, path, json):
                sent.append((self.token, method, path, json))

        self.enterContext(patch("netops.netbox.NetBox", FakeNetBox))
        self.enterContext(patch("netops.intent.rendered", netbox(self.INTENDED)))
        before = agreed(RUNNING)
        was = sha256(before.encode()).hexdigest()
        intent.record(LEAF, {"info": EOS_INFO, "config": RUNNING + "end\n"})
        token, method, path, body = sent.pop()
        self.assertEqual((token, method, path), ("AGREED_TOKEN", "PATCH", "plugins/netops/agreed/7"))
        self.assertEqual((body["was"], body["agreed"]), (was, before), "the switch is as before")
        self.assertEqual([note["state"] for note in body["differences"]], ["netbox"])
        intent.record(LEAF, {"info": EOS_INFO, "config": self.INTENDED + "end\n"})
        self.assertEqual(
            sent.pop()[-1], {"was": was, "agreed": agreed(self.INTENDED), "differences": []}
        )

    def test_nothing_to_push_when_the_switch_matches(self):
        found = self.gate(running=self.INTENDED)
        self.assertTrue(found["converged"])
        self.assertEqual(found["send"], "")

    def test_lines_the_cli_would_misread_are_refused(self):
        with self.assertRaisesRegex(Refused, "printable ASCII"):
            self.gate(intended=RUNNING.replace("users access port", "users? port"))

    def test_the_cli_plans_only_through_the_playbook_and_prints_refusals(self):
        base = ["--inventory", str(ROOT / "examples/inventory.yml"), "intent", "leaf-01"]

        def run(*extra):
            out = io.StringIO()
            with patch("sys.stdout", out):
                code = cli.run(cli.parser().parse_args(base + list(extra)))
            return code, json.loads(out.getvalue()) if out.getvalue() else None

        with self.assertRaisesRegex(ValueError, "automation/write/intent.yml"):
            run()
        self.assertEqual(run("--emit-vars")[1]["target"]["name"], "leaf-01")
        with tempfile.TemporaryDirectory() as tmp:
            observed = Path(tmp) / "observed.json"
            observed.write_text(
                json.dumps({"leaf-01": {"info": EOS_INFO, "config": RUNNING + "end\n"}})
            )
            with patch("netops.intent.rendered", netbox(self.INTENDED)):
                code, plan = run("--emit-vars", "--observed", str(observed))
                self.assertEqual(plan["send"], "interface Ethernet2\n   description users port\n")
                err = io.StringIO()
                stale = [
                    "netops",
                    *base,
                    "--emit-vars",
                    "--observed",
                    str(observed),
                    "--approve",
                    "0" * 64,
                ]
                with patch("sys.argv", stale), patch("sys.stderr", err):
                    self.assertEqual(cli.main(), 1)
                self.assertIn("intent refused: the switch, NetBox or the changes moved", err.getvalue())

    def test_netbox_must_know_the_same_hardware(self):
        class FakeNetBox:
            def one(self, path, **query):
                return {"id": 7, "serial": "OTHER"}

        with (
            patch("netops.netbox.NetBox", FakeNetBox),
            self.assertRaisesRegex(Refused, "look which switch it is, then correct NetBox"),
        ):
            intent.rendered(LEAF, SimpleNamespace(serial="LAB1004"))

    def test_a_switch_without_a_merged_baseline_is_never_planned(self):
        """Its empty NetBox ports would read as: remove every description and VLAN."""
        asked = []

        class FakeNetBox:
            tags = []
            template = "Configuration standard"

            def one(self, path, **query):
                return {"id": 7, "serial": "LAB1004", "tags": self.tags}

            def api(self, method, path, **query):
                asked.append((path, query.get("params")))
                if method == "POST":
                    return {"content": "hostname leaf-01", "configtemplate": {"name": self.template}}
                return {"agreed": "vlan 10\n", "scope": ["vlan 10"], "approved": {"vlan 10": {}}}

        facts = SimpleNamespace(serial="LAB1004")
        with patch("netops.netbox.NetBox", FakeNetBox):
            with self.assertRaisesRegex(Refused, "no merged baseline"):
                intent.rendered(LEAF, facts)
            FakeNetBox.tags = [{"id": 1, "slug": "netbox-managed"}]
            found = intent.rendered(LEAF, facts, "12")
            last = asked[-1]
            FakeNetBox.template = "made in NetBox"
            with self.assertRaisesRegex(Refused, "config template 'made in NetBox'"):
                intent.rendered(LEAF, facts)
        self.assertEqual(
            (found["config"], found["agreed"], found["scope"], found["approved"], found["unreviewed"]),
            ("hostname leaf-01", "vlan 10\n", ["vlan 10"], {"vlan 10": {}}, []),
        )
        self.assertEqual(last, ("plugins/netops/agreed/7", {"branch": "12"}))

    def test_a_plan_names_the_merges_its_lines_come_from(self):
        def merge(number, by, day):
            return {"branch": number, "name": f"CHG-{number}", "merged": f"2026-07-{day}", "by": by}

        first, second = merge(9, "jane-adm", "02"), merge(12, "joe-adm", "01")
        said = netbox(self.INTENDED + "vlan 30\n")(None) | {
            "approved": {
                "interface Ethernet2": first,
                "vlan 30": second,
                "interface Ethernet3": merge(3, "somebody", "03"),
            }
        }
        raw = {"info": EOS_INFO, "config": RUNNING + "end\n"}
        plan = intent.push(LEAF, raw, render=lambda *_: said)["plan"]
        self.assertEqual(
            plan["approved"], [second | {"on": ["vlan 30"]}, first | {"on": ["interface Ethernet2"]}]
        )

    def test_values_nobody_reviewed_stop_a_push_of_the_standard(self):
        """Somebody changed a config context, or the context data of the switch, on a page of NetBox."""
        path = ROOT / "tests/example"
        context = contexts.Contexts(path).merged("eos", "lab").values

        class FakeNetBox:
            live = context

            def one(self, path, **query):
                slugs = {"platform": "eos", "site": "lab", "role": "leaf", "device_type": "a"}
                return {
                    "id": 7,
                    "serial": "LAB1004",
                    "tags": [{"slug": "netbox-managed"}],
                    "config_context": self.live,
                } | {key: {"slug": slug} for key, slug in slugs.items()}

            def api(self, method, path, **query):
                if method == "POST":
                    template = {"name": sections.TEMPLATE}
                    return {"content": RUNNING + "ntp server 10.1.0.1\n", "configtemplate": template}
                if path.startswith("dcim/"):
                    return {"results": [], "next": None}
                return {"agreed": agreed(RUNNING), "scope": None}

        raw = {"info": EOS_INFO, "config": RUNNING + "end\n"}
        with (
            patch("netops.netbox.NetBox", FakeNetBox),
            patch.dict(os.environ, {"NETOPS_STANDARDS_DIR": str(path / "standards")}),
        ):
            self.assertIn("10.1.0.1", intent.push(LEAF, raw, blocks=["ntp"])["send"])
            FakeNetBox.live = context | {"ntp": {"servers": ["10.66.0.1"]}}
            with self.assertRaisesRegex(Refused, r"nobody reviewed.*ntp\.servers.*10\.66\.0\.1"):
                intent.push(LEAF, raw, blocks=["ntp"])
            self.assertTrue(intent.push(LEAF, raw)["converged"], "ports and VLANs do not use them")


class Revision(unittest.TestCase):
    def test_only_an_unchanged_commit_names_the_revision(self):
        def git(*args):
            identity = (
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@localhost",
                "-c",
                "commit.gpgsign=false",
            )
            return subprocess.run(
                ["git", *identity, *args], capture_output=True, text=True, check=True
            ).stdout.strip()

        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            self.assertIsNone(intent._revision())
            git("init", "-q")
            Path("inventory").mkdir()
            settings = Path("inventory/onboarding.yml")
            settings.write_text("one\n")
            Path(".gitignore").write_text("*.private.yml\n")
            git("add", ".")
            git("commit", "-qm", "one")
            first = git("rev-parse", "HEAD")
            self.assertEqual(intent._revision(), first)
            settings.write_text("two\n")
            self.assertIsNone(intent._revision(), "changed since the commit")
            git("commit", "-qam", "two")
            self.assertNotIn(intent._revision(), (None, first))
            for name in ("intent-windows.yml", "windows.private.yml"):
                extra = Path("inventory", name)
                extra.write_text("[]\n")
                self.assertIsNone(intent._revision(), f"{name} is not in the commit")
                extra.unlink()


class Rows(list):
    """A related-object manager as the configlets use it (`.all()`)."""

    def all(self):
        return self


def port(name, description="", enabled=True, mode=None, untagged=None, tagged=(), template=None):
    return SimpleNamespace(
        name=name,
        description=description,
        enabled=enabled,
        mode=mode,
        mgmt_only=False,
        custom_field_data={"port_template": template},
        untagged_vlan=SimpleNamespace(vid=untagged) if untagged else None,
        tagged_vlans=Rows(SimpleNamespace(vid=v) for v in tagged),
    )


def render(platform, block, interfaces=(), vlans=(), voice=None, **more):
    env = SandboxedEnvironment(loader=FileSystemLoader(str(ROOT / "tests/example")))
    env.filters |= sections.FILTERS
    device = SimpleNamespace(
        name="sw",
        interfaces=Rows(interfaces),
        site=SimpleNamespace(
            vlans=Rows(
                SimpleNamespace(
                    vid=v, name=n, role=SimpleNamespace(slug="voice") if v == voice else None
                )
                for v, n in vlans
            )
        ),
    )
    text = env.get_template(f"standards/configlets/{platform}/{block}.j2").render(device=device, **more)
    return "".join(line + "\n" for line in text.splitlines() if line.strip())


class Baseline(unittest.TestCase):
    """What a switch has today, as NetBox values."""

    def test_switch_lines_become_netbox_values_that_render_the_same_lines(self):
        found = sections.parse("eos", sections.owned(RUNNING, STANDARD, STANDARD["push"]))
        self.assertEqual(found["vlans"], {10: "users", 20: "servers"})
        self.assertEqual(
            found["ports"]["Ethernet3"],
            {
                "description": "to leaf-02",
                "enabled": True,
                "mode": "tagged",
                "untagged": None,
                "tagged": [10, 20],
            },
        )
        self.assertIsNone(found["ports"]["Ethernet1"]["mode"])
        ports = [
            port(name, v["description"], v["enabled"], v["mode"], v["untagged"], v["tagged"])
            for name, v in found["ports"].items()
        ]
        rendered = render("eos", "vlans", vlans=found["vlans"].items()) + render(
            "eos", "interfaces", ports
        )
        self.assertEqual(rendered, owned_text(RUNNING))

    def test_allowed_lists_expand(self):
        self.assertEqual(sections.vlan_ids("10-11,20,30-32"), [10, 11, 20, 30, 31, 32])
        self.assertEqual(sections.vlan_ids("none"), [])


class Configlets(unittest.TestCase):
    PORTS = (
        port("Ethernet1", "core-01 Ethernet3"),
        port("Ethernet2", "users access port", mode="access", untagged=10),
        port("Ethernet3", "to leaf-02", mode="tagged", tagged=(20, 10)),
        port("Ethernet4"),
        port("Management1", "oob"),
    )

    def test_eos_netbox_data_renders_what_the_switch_prints(self):
        rendered = render(
            "eos", "vlans", vlans=((10, "users"), (20, "servers"), (1, "default"))
        ) + render("eos", "interfaces", self.PORTS)
        self.assertEqual(rendered, owned_text(RUNNING))

    def test_a_vlan_with_the_default_name_has_no_name_line(self):
        self.assertEqual(
            render("eos", "vlans", vlans=((30, "VLAN0030"), (40, "cams"))),
            "vlan 30\nvlan 40\n   name cams\n",
        )

    def test_eos_trunk_native_vlan_and_a_disabled_port(self):
        rendered = render(
            "eos",
            "interfaces",
            (port("Ethernet5", mode="tagged-all", untagged=99), port("Ethernet6", enabled=False)),
        )
        self.assertEqual(
            rendered,
            "interface Ethernet5\n   switchport trunk native vlan 99\n   switchport mode trunk\n"
            "interface Ethernet6\n   shutdown\n",
        )

    def test_ios_ports_name_the_access_mode(self):
        rendered = render(
            "ios",
            "interfaces",
            (
                port("GigabitEthernet1/0/1", "users", mode="access", untagged=10),
                port("GigabitEthernet1/0/2", mode="tagged", tagged=(10, 11, 12), enabled=False),
                port("Vlan10", "gateway"),
            ),
        )
        self.assertEqual(
            rendered,
            "interface GigabitEthernet1/0/1\n description users\n switchport access vlan 10\n"
            " switchport mode access\n"
            "interface GigabitEthernet1/0/2\n switchport trunk allowed vlan 10-12\n switchport mode trunk\n"
            " shutdown\n",
        )
