"""NetBox intent push: owned sections and exact lines (netops.sections), the push gate (netops.intent), and the
configlets that turn NetBox data into those sections."""

import io
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from jinja2 import FileSystemLoader
from jinja2.sandbox import SandboxedEnvironment

from netops import Refused, change, cli, intent, sections, standard
from netops_inventory import onboard
from netops_inventory.model import inventory

ROOT = Path(__file__).resolve().parents[1]
LEAF = next(d for d in inventory(ROOT / "examples/inventory.yml") if d.name == "leaf-01")
EOS_INFO = "Arista DCS-7050SX3-48YC8-F\nSerial number: LAB1004\nSoftware image version: 4.32.2F"
STANDARD = yaml.safe_load((ROOT / "standards/platforms/eos.yml").read_text(encoding="utf-8"))[
    "standard"
]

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


def owned_text(config):
    return sections.text(sections.owned(config, STANDARD, STANDARD["push"]))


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
        changes = sections.plan("eos", STANDARD, RUNNING, intended)["changes"]
        self.assertEqual(
            changes,
            [
                {"parents": ["interface Ethernet2"], "lines": ["description users port"]},
                {
                    "parents": ["interface Ethernet3"],
                    "lines": ["switchport trunk allowed vlan 10,20,30"],
                },
            ],
        )

    def test_removing_values_negates_them_and_a_description_without_its_text(self):
        intended = RUNNING.replace("   description users access port\n", "").replace(
            "   switchport access vlan 10\n", ""
        )
        changes = sections.plan("eos", STANDARD, RUNNING, intended)["changes"]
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
        plan = sections.plan("eos", STANDARD, RUNNING, intended)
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
        self.assertEqual(sections.plan("eos", STANDARD, after, intended)["changes"], [])
        self.assertIn("interface Ethernet4", [line for _, line in sections.changed_blocks(rows)])
        self.assertNotIn("hostname leaf-01", [line for _, line in sections.changed_blocks(rows)])
        same = sections.highlight(RUNNING, STANDARD, RUNNING)
        self.assertEqual({mark for mark, _ in same}, {" "})
        self.assertEqual(sections.changed_blocks(same), [])

    def test_a_removed_vlan_is_marked_even_when_the_switch_prints_it_in_a_group(self):
        running = "vtp mode transparent\nvlan 20,30\n!\ninterface GigabitEthernet1/0/1\n switchport trunk allowed vlan 1-5\n switchport trunk allowed vlan add 9\n switchport mode trunk\nend\n"
        standard = yaml.safe_load((ROOT / "standards/platforms/ios.yml").read_text("utf-8"))["standard"]
        rows = sections.highlight(running, standard, running.replace("vlan 20,30", "vlan 20"))
        self.assertEqual([row for row in rows if row[0] != " "], [("-", "vlan 30")])
        self.assertIn((" ", " switchport trunk allowed vlan add 9"), rows, "printed as the switch does")

    def test_a_port_missing_on_either_side_is_refused_not_negated(self):
        missing = RUNNING.replace("interface Ethernet4\n", "")
        with self.assertRaisesRegex(ValueError, "on the switch, not in NetBox: interface Ethernet4"):
            sections.plan("eos", STANDARD, RUNNING, missing)
        with self.assertRaisesRegex(ValueError, "in NetBox, not on the switch: interface Ethernet4"):
            sections.plan("eos", STANDARD, missing, RUNNING)

    def test_vlan_lists_print_like_the_switch(self):
        self.assertEqual(sections.vlan_list([40, 10, 11, 20, 21, 22], "eos"), "10-11,20-22,40")
        self.assertEqual(sections.vlan_list([10, 11, 20, 21, 22], "ios"), "10,11,20-22")
        self.assertEqual(sections.vlan_list([], "eos"), "none")


@patch.dict(os.environ, {"NETOPS_STANDARDS_DIR": str(ROOT / "standards")})
class Lockout(unittest.TestCase):
    """A push never cuts the switch off, and never removes a VLAN someone it does not know still uses."""

    IOS = yaml.safe_load((ROOT / "standards/platforms/ios.yml").read_text(encoding="utf-8"))["standard"]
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

    def plan(self, *swaps, uplinks=(), address="192.0.2.10"):
        intended = self.SWITCH
        for old, new in swaps:
            self.assertEqual(intended.count(old), 1, old)
            intended = intended.replace(old, new)
        return sections.plan("ios", self.IOS, self.SWITCH, intended, address=address, uplinks=uplinks)[
            "changes"
        ]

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
            for uplinks in ((), ("GigabitEthernet1/0/24",)):
                with (
                    self.subTest(swap=swap, uplinks=uplinks),
                    self.assertRaisesRegex(ValueError, "way to this switch"),
                ):
                    self.plan(swap, uplinks=uplinks)

    def test_a_documented_uplink_frees_the_other_trunks(self):
        self.plan(("allowed vlan 10,30,99", "allowed vlan 10,30"), uplinks=("GigabitEthernet1/0/2",))

    def test_a_vlan_in_use_outside_the_pushed_lines_stays(self):
        gone = ("vlan 30\n name voice\n", "")
        with self.assertRaisesRegex(ValueError, "VLAN 30 is still used by GigabitEthernet1/0/1"):
            self.plan(gone)
        with self.assertRaisesRegex(ValueError, "VLAN 99 is still used by Port-channel1.*by Vlan99"):
            self.plan(("vlan 99\n name management\n", ""))

    def test_port_channel_members_are_left_to_the_port_channel(self):
        member = "allowed vlan 10,99\n switchport mode trunk\n channel-group"
        with self.assertRaisesRegex(ValueError, "1/0/23 belongs to a port-channel"):
            self.plan((member, member.replace("10,99", "10,30,99")))
        self.plan(
            ("interface GigabitEthernet1/0/23\n", "interface GigabitEthernet1/0/23\n description lag\n")
        )

    def test_a_switch_cloudvision_manages_is_refused(self):
        agent = "daemon TerminAttr\n   exec /usr/bin/TerminAttr -cvaddr=192.0.2.9:9910 -taillogs\n   no shutdown\n"
        with self.assertRaisesRegex(ValueError, "CloudVision manages"):
            sections.plan("eos", STANDARD, agent + RUNNING, RUNNING)
        with self.assertRaisesRegex(Refused, "CloudVision manages"):
            change.observed(LEAF, {"info": EOS_INFO, "config": agent + RUNNING})
        with (
            tempfile.TemporaryDirectory() as folder,
            patch(
                "netops.change.exception",
                lambda device: onboard.cloudvision_exception(path, device.name, today),
            ),
        ):
            path, today = str(Path(folder, "onboarding.yml")), date(2026, 1, 31)
            networks = "management_networks: [192.0.2.0/24]\n"
            Path(path).write_text(networks + "cloudvision_exceptions: {leaf-01: 2026-01-31}\n")
            raw = {"info": EOS_INFO, "config": agent + RUNNING}
            intended = RUNNING.replace("users access port", "users port")
            allowed = intent.push(LEAF, raw, render=lambda device, facts: intended)
            self.assertIn("description users port", allowed["send"])
            today += timedelta(days=1)
            with self.assertRaisesRegex(Refused, "cloudvision_exceptions"):
                change.observed(LEAF, raw)
            Path(path).write_text(networks + "cloudvision_exceptions: [leaf-01]\n")
            with self.assertRaisesRegex(ValueError, "last day"):
                change.observed(LEAF, raw)
        collector = agent.replace("-cvaddr=192.0.2.9:9910", "-grpcaddr=0.0.0.0:6042")
        sections.plan("eos", STANDARD, collector + RUNNING, RUNNING)

    def test_long_vlan_lists_are_sent_as_differences(self):
        odd = ",".join(str(v) for v in range(101, 401, 2))
        old = f"interface GigabitEthernet1/0/9\n switchport trunk allowed vlan {odd}\n switchport mode trunk\n"
        new = old.replace("vlan 101,103,", "vlan 101,104,")
        running, intended = (self.SWITCH.replace("end\n", x + "end\n") for x in (old, new))
        plan = sections.plan("ios", self.IOS, running, intended)
        self.assertEqual(
            plan["changes"][0]["lines"],
            ["switchport trunk allowed vlan add 104", "switchport trunk allowed vlan remove 103"],
        )
        bare = self.SWITCH.replace("end\n", "interface GigabitEthernet1/0/9\nend\n")
        plan = sections.plan("ios", self.IOS, bare, running)
        lines = [x for x in plan["changes"][0]["lines"] if "allowed" in x]
        self.assertTrue(lines[0].startswith("switchport trunk allowed vlan 101,"))
        self.assertTrue(all(x.startswith("switchport trunk allowed vlan add ") for x in lines[1:]))
        self.assertLess(max(map(len, lines)), 240)
        self.assertEqual(",".join(x.split()[-1] for x in lines), odd)
        self.assertIn("no switchport trunk allowed vlan", plan["rollback"][0]["lines"])


class Standard(unittest.TestCase):
    """Blocks of the standard somebody chooses to push, and the passwords in them."""

    IOS = Lockout.IOS

    def lines(self, platform, rules, running, intended, *names, **more):
        running = "archive\n path flash:a\n" + running
        plan = sections.plan(platform, rules, running, intended, names=names, **more)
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
        sent, _ = self.lines("ios", self.IOS, "", want, "aaa")
        self.assertIn("key <secret tacacs>", sent[-1])

    def test_a_plan_never_shows_what_the_switch_has_as_password(self):
        have = "tacacs-server host 192.0.2.1 key 7 0822455D0A16\ntacacs-server host 192.0.2.2 key 7 070C285F4D06\n"
        want = "tacacs-server host 192.0.2.1 key <secret tacacs>\n"
        sent, back = self.lines("eos", STANDARD, have, want, "aaa")
        self.assertEqual(sent, ["no tacacs-server host 192.0.2.2"])
        self.assertEqual(back, "tacacs-server host 192.0.2.2 key <secret hidden>\n")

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


@patch.dict(os.environ, {"NETOPS_STANDARDS_DIR": str(ROOT / "standards")})
class PushGate(unittest.TestCase):
    INTENDED = RUNNING.replace("users access port", "users port")

    def gate(self, running=RUNNING, intended=INTENDED, approval=None, **kwargs):
        raw = {"info": EOS_INFO, "config": running}
        return intent.push(LEAF, raw, approval, render=lambda device, facts: intended, **kwargs)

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
        intended = RUNNING + "tacacs-server host 192.0.2.40 key <secret tacacs>\n"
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
            observed.write_text(json.dumps({"leaf-01": {"info": EOS_INFO, "config": RUNNING}}))
            with patch("netops.intent.rendered", return_value=self.INTENDED):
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
            self.assertRaisesRegex(Refused, "sync the device"),
        ):
            intent.rendered(LEAF, SimpleNamespace(serial="LAB1004"))

    def test_a_switch_without_a_merged_baseline_is_never_planned(self):
        """Its empty NetBox ports would read as: remove every description and VLAN."""

        class FakeNetBox:
            tags = []

            def one(self, path, **query):
                return {"id": 7, "serial": "LAB1004", "tags": self.tags}

            def api(self, method, path, **query):
                return {"content": "hostname leaf-01"}

        facts = SimpleNamespace(serial="LAB1004")
        with patch("netops.netbox.NetBox", FakeNetBox):
            with self.assertRaisesRegex(Refused, "no merged baseline"):
                intent.rendered(LEAF, facts)
            FakeNetBox.tags = [{"id": 1, "slug": "netbox-managed"}]
            self.assertEqual(intent.rendered(LEAF, facts), "hostname leaf-01")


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
    env = SandboxedEnvironment(loader=FileSystemLoader(str(ROOT)))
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
    """tools/intent_baseline.py: what a switch has today, as NetBox values."""

    def test_switch_lines_become_netbox_values_that_render_the_same_lines(self):
        found = sections.parse(sections.owned(RUNNING, STANDARD, STANDARD["push"]))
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
