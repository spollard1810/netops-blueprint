"""Cisco pushes against the emulated IOS-XE command line (lab/devices/ios): what NetBox renders is sent line by line
to a stateful CLI and read back, like automation/write/intent.yml does with a switch."""

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from test_intent import port, render

from lab.devices.ios import contract
from lab.devices.ios.emulator import Shell, Switch, Terminal
from netops import collectors, observed, oxidized, sections
from netops.catalog import definition
from netops.change import meanwhile
from netops_inventory.model import inventory

ROOT = Path(__file__).resolve().parents[1]
SEED = (ROOT / "lab/devices/configs/lab-ios1.cfg").read_text(encoding="utf-8")
STANDARD = yaml.safe_load(
    (ROOT / "tests/example/standards/platforms/ios.yml").read_text(encoding="utf-8")
)["standard"]


def send(shell, changes):
    """What ios_config does with netops's changes; returns the first refusal, or None."""
    shell.run("configure terminal")
    for change in changes:
        for line in change["parents"] + change["lines"]:
            answer = shell.run(line)
            if re.search(r"(?m)^% ?(?:Invalid|Incomplete|Ambiguous)|^%You must", answer):
                shell.run("end")
                return answer
    shell.run("end")
    return None


class Push(unittest.TestCase):
    def setUp(self):
        self.shell = Shell(Switch(SEED))
        self.now = sections.parse("ios", sections.owned(self.running(), STANDARD, STANDARD["push"]))
        self.agreed = ""
        self.look()

    def running(self):
        return self.shell.run("show running-config")

    def netbox(self):
        """The configuration NetBox renders for the values in self.now."""
        ports = [
            port(
                *(n, v["description"], v["enabled"], v["mode"], v["untagged"], v["tagged"]),
                template=v.get("template"),
            )
            for n, v in self.now["ports"].items()
        ]
        vlans = self.now["vlans"].items()
        return render("ios", "vlans", vlans=vlans) + render(
            "ios", "interfaces", ports, vlans, voice=30, for_push=True
        )

    def look(self):
        """NetBox looks at the switch, as it does after every push."""
        self.agreed = sections.settle("ios", STANDARD, self.running(), self.netbox(), self.agreed)

    def plan(self, **more):
        return sections.plan("ios", STANDARD, self.running(), self.netbox(), self.agreed, **more)

    def test_the_imported_baseline_sends_nothing(self):
        self.assertEqual(self.plan()["changes"], [])
        self.assertNotIn("GigabitEthernet0/0", self.now["ports"], "the management port is never pushed")
        self.assertEqual(self.now["ports"]["GigabitEthernet1/0/3"]["mode"], "access")
        self.assertEqual(len(self.now["ports"]["GigabitEthernet1/0/23"]["tagged"]), 18)

    def test_a_push_converges_and_its_rollback_restores_the_switch(self):
        before = contract.configuration(self.running())
        self.now["vlans"] |= {40: "cameras", 131: "VLAN0131"}
        del self.now["vlans"][20]
        ports = self.now["ports"]
        ports["GigabitEthernet1/0/2"] |= {"description": "", "untagged": 40}
        ports["GigabitEthernet1/0/3"] |= {"untagged": 131}
        ports["GigabitEthernet1/0/4"] |= {"enabled": True, "mode": "tagged", "tagged": [10, 40]}
        ports["GigabitEthernet1/0/23"]["tagged"] = [v for v in range(101, 131)]
        plan = self.plan()
        self.assertIsNone(send(self.shell, plan["changes"]))
        self.assertEqual(self.plan()["changes"], [], self.running())
        self.assertIn(" switchport trunk allowed vlan 101-130\n", self.running())
        self.assertIsNone(send(self.shell, plan["rollback"]))
        self.assertEqual(contract.configuration(self.running()), before)

    def test_name_servers_share_a_line_and_are_pushed_one_by_one(self):
        shared = "\nip name-server 192.0.2.20 192.0.2.21\n"
        self.assertIn(shared, self.running())

        def plan(*servers, **more):
            intended = self.netbox() + render("ios", "dns", dns={"servers": servers})
            look = "ios", STANDARD, self.running(), intended, self.agreed
            return sections.plan(*look, names=["dns"], **more)

        self.assertEqual(plan("192.0.2.20", "192.0.2.21", exact=True)["changes"], [])
        more = plan("192.0.2.20", "192.0.2.21", "192.0.2.22")["changes"]
        self.assertEqual(more, [{"parents": [], "lines": ["ip name-server 192.0.2.22"]}])
        other = "192.0.2.22", "192.0.2.20"
        change = plan(*other, exact=True)
        self.assertIsNone(send(self.shell, change["changes"]))
        self.assertEqual(plan(*other, exact=True)["changes"], [], self.running())
        self.assertIsNone(send(self.shell, change["rollback"]))
        self.assertIn(shared, self.running())

    def test_a_banner_pasted_into_a_console_is_the_one_of_the_standard(self):
        """`^C`, as the switch prints the end of one, would be two characters there: `C` would come into the text."""
        for text in ("Authorized access only.\nActivity is logged.", "Dial #1, ~2 or |3: 100% yours"):
            with self.subTest(text):
                pasted = render("ios", "banner", banner={"login": text}, for_push=True)
                self.assertIsNone(send(self.shell, [{"parents": [], "lines": pasted.splitlines()}]))
                self.assertIn("\n" + render("ios", "banner", banner={"login": text}), self.running())

    def test_the_monitor_mode_is_on_before_the_port_asks_anybody(self):
        port, ready = "GigabitEthernet1/0/5", ["dot1x system-auth-control"]
        ready += ["aaa authentication dot1x default group radius"]
        self.assertIsNone(send(self.shell, [{"parents": [], "lines": ready}]))
        self.now["ports"][port] |= {"mode": "access", "template": "dot1x-monitor"}
        plan = self.plan()
        (lines,) = [c["lines"] for c in plan["changes"] if c["parents"] == [f"interface {port}"]]
        self.assertLess(
            lines.index("authentication open"), lines.index("authentication port-control auto")
        )
        self.assertIsNone(send(self.shell, plan["changes"]))
        self.assertEqual(self.plan()["changes"], [], self.running())

    def test_port_templates_come_change_and_go(self):
        ports = self.now["ports"]
        names = ("GigabitEthernet1/0/1", "GigabitEthernet1/0/5", "GigabitEthernet1/0/6")
        for name, template in zip(names, ("dot1x", "mab", "edge"), strict=True):
            ports[name] |= {"mode": "access", "template": template}
        with self.assertRaisesRegex(
            ValueError, "missing: dot1x system-auth-control, aaa authentication dot1x"
        ):
            self.plan()
        ready = ["dot1x system-auth-control", "aaa authentication dot1x default group radius"]
        self.assertIsNone(send(self.shell, [{"parents": [], "lines": ready}]))
        before = contract.configuration(self.running())
        plan = self.plan()
        self.assertIsNone(send(self.shell, plan["changes"]))
        self.assertEqual(self.plan()["changes"], [], self.running())
        self.assertIn(" switchport voice vlan 30\n", self.running())
        lines = sections.template_lines(self.running(), STANDARD)
        self.assertEqual(lines[names[2]], {"spanning-tree portfast", "spanning-tree bpduguard enable"})
        self.assertIsNone(send(self.shell, plan["rollback"]))
        self.assertEqual(contract.configuration(self.running()), before)

        send(self.shell, plan["changes"])
        self.look()
        ports[names[0]]["template"], ports[names[1]]["template"] = "plain", None
        self.assertIsNone(send(self.shell, self.plan()["changes"]))
        self.look()
        lines = sections.template_lines(self.running(), STANDARD)
        self.assertEqual(lines[names[0]], set(), "plain takes the lines away")
        self.assertIn("mab", lines[names[1]], "without a template they are nobody's business")

        by_hand = [
            {"parents": [f"interface {names[2]}"], "lines": ["no spanning-tree bpduguard enable"]}
        ]
        self.assertIsNone(send(self.shell, by_hand))
        self.look()
        plan = self.plan()
        self.assertEqual(plan["changes"], [])
        self.assertEqual(
            plan["left"],
            [
                f"interface {names[2]}: the switch has nothing, NetBox spanning-tree bpduguard enable",
            ],
        )
        ports[names[2]]["template"] = "mab"
        with self.assertRaisesRegex(ValueError, f"changed on the switch and in NetBox.*{names[2]}"):
            self.plan()

    def test_no_port_template_that_could_cut_off_the_switch(self):
        self.now["ports"]["GigabitEthernet1/0/23"]["template"] = "edge"
        with self.assertRaisesRegex(ValueError, "1/0/23 may be the way to this switch"):
            self.plan(uplinks=["GigabitEthernet1/0/23"])

    def test_a_long_vlan_list_reaches_the_switch_and_comes_back(self):
        before = contract.configuration(self.running())
        vids = list(range(1001, 1400, 3))
        self.now["ports"]["GigabitEthernet1/0/4"] |= {"enabled": True, "mode": "tagged", "tagged": vids}
        self.now["ports"]["GigabitEthernet1/0/23"]["tagged"] = vids
        plan = self.plan()
        self.assertLess(max(len(line) for c in plan["changes"] for line in c["lines"]), 240)
        self.assertIsNone(send(self.shell, plan["changes"]))
        self.assertEqual(self.plan()["changes"], [], self.running())
        self.assertIsNone(send(self.shell, plan["rollback"]))
        self.assertEqual(contract.configuration(self.running()), before)

    def test_a_rejected_line_leaves_half_a_change_and_the_rollback_removes_it(self):
        before = contract.configuration(self.running())
        self.now["vlans"] |= {40: "cameras", 41: "two words"}
        plan = self.plan()
        self.assertIn("% Invalid input", send(self.shell, plan["changes"]))
        self.assertIn("vlan 40\n name cameras\n", self.running(), "IOS keeps what it accepted")
        send(self.shell, plan["rollback"])
        self.assertEqual(contract.configuration(self.running()), before)

    def test_a_failed_push_takes_back_only_its_own_lines(self):
        """What automation/write/_undo.yml does when somebody else types on the switch during a push."""
        before, shell, somebody = self.running(), self.shell, Shell(self.shell.switch, "bob")
        self.now["vlans"] |= {40: "cameras", 41: "two words"}
        self.now["ports"]["GigabitEthernet1/0/2"] |= {"description": "camera 1", "untagged": 40}
        write = {"changes": self.plan()["changes"]}
        typed = [
            {"parents": ["interface GigabitEthernet1/0/6"], "lines": ["description printer", "exit"]},
            {"parents": [], "lines": ["logging host 192.0.2.77"]},
        ]
        others = ["logging host 192.0.2.77", "interface GigabitEthernet1/0/6: description printer"]

        def told():
            return meanwhile("ios", before, self.running(), write)

        with patch("lab.devices.ios.emulator.time.monotonic", return_value=0) as clock:
            shell.run("configure terminal revert timer 5")
            shell.run("end")
            self.assertIn("% Invalid input", send(shell, write["changes"]))
            self.assertIsNone(send(somebody, typed))
            self.assertEqual((told()["others"], told()["ours"][0]), (others, "vlan 40"))
            self.assertIsNone(send(shell, [{"parents": [], "lines": told()["undo"]}]))
            self.assertEqual((told()["others"], told()["ours"]), (others, []))
            shell.run("configure confirm")
            clock.return_value = 301
            self.assertEqual(told()["others"], others, "nothing puts it back later")

    def test_the_switch_undoes_what_nobody_confirms(self):
        before = contract.configuration(self.running())
        change = [{"parents": ["interface GigabitEthernet1/0/1"], "lines": ["shutdown"]}]
        shell = self.shell

        def pending():
            return "No Rollback" not in shell.run("show archive config rollback timer")

        for last, kept in (("configure confirm", True), ("configure revert now", False), ("", False)):
            with (
                self.subTest(last),
                patch("lab.devices.ios.emulator.time.monotonic", return_value=0) as clock,
            ):
                shell.run("configure terminal revert timer 5")
                shell.run("end")
                self.assertTrue(pending())
                self.assertIsNone(send(shell, change))
                self.assertNotEqual(contract.configuration(self.running()), before)
                shell.run(last)
                clock.return_value = 301
                self.assertFalse(pending())
                self.assertEqual(contract.configuration(self.running()) != before, kept)
                send(shell, [{"parents": change[0]["parents"], "lines": ["no shutdown"]}])

    def test_a_switch_that_cannot_undo_a_change_is_refused(self):
        send(self.shell, [{"parents": [], "lines": ["no archive"]}])
        self.assertIn("not enabled", self.shell.run("configure terminal revert timer 5"))
        with self.assertRaisesRegex(ValueError, "no configuration archive"):
            self.plan()
        archive = {"parents": ["archive"], "lines": ["path flash:a", "maximum 9", "maximum 5"]}
        self.assertIsNone(send(self.shell, [archive]))
        self.assertIn("\narchive\n path flash:a\n maximum 5\n", self.running())
        self.assertEqual(self.plan()["changes"], [])

    def test_a_vtp_server_gets_no_vlans_because_its_configuration_hides_them(self):
        self.shell.run("configure terminal")
        self.shell.run("vtp mode server")
        self.shell.run("end")
        self.assertNotIn("\nvlan 10\n", self.running())
        plan = self.plan()
        self.assertEqual(plan["changes"], [], "its VLANs do not look as if they were missing")
        self.assertRegex(plan["know"][-1], "no VLAN is compared or sent.*vtp mode transparent")
        ports = self.now["ports"]
        ports["GigabitEthernet1/0/2"]["description"] = "printer"
        self.assertEqual(
            self.plan()["changes"],
            [{"parents": ["interface GigabitEthernet1/0/2"], "lines": ["description printer"]}],
        )
        ports["GigabitEthernet1/0/2"]["untagged"] = 30
        with self.assertRaisesRegex(ValueError, "vtp mode transparent"):
            self.plan()


class Archive(unittest.TestCase):
    def test_every_reader_identifies_the_same_hardware(self):
        shell = Shell(Switch(SEED, serial="EMU1"))
        version, hardware = shell.run("show version"), shell.run("show inventory")
        facts = collectors.switch_facts("ios", version)
        self.assertEqual((facts.model, facts.serial, facts.version), ("C9300-24T", "EMU1", "17.12.04"))
        header = version.splitlines()[0] + "\n" + hardware
        self.assertEqual(oxidized.parse("ios", header, ""), facts)
        device = next(d for d in inventory(ROOT / "lab/devices/inventory.yml") if d.name == "lab-ios1")
        self.assertEqual(definition(ROOT / "catalog", device, facts)["part_number"], "C9300-24T")

    def test_secrets_in_the_lab_configuration_would_be_caught_before_publishing(self):
        self.assertTrue(observed.leftover_secrets(SEED))


class CommandLine(unittest.TestCase):
    def setUp(self):
        self.switch = Switch(SEED)
        self.shell = Shell(self.switch)

    def test_contract(self):
        for name, problem in contract.check(self.shell.run, "GigabitEthernet1/0/20"):
            with self.subTest(name):
                self.assertIsNone(problem)

    def test_the_seed_is_what_the_switch_prints(self):
        self.assertEqual(contract.configuration(self.switch.text()), contract.configuration(SEED))

    def test_unsaved_changes_are_lost_on_restart_and_saved_ones_are_not(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory, "startup-config")
            store.write_text(SEED)
            shell = Shell(Switch(SEED, store=store))
            for line in ("conf t", "hostname saved", "end", "copy running-config startup-config", ""):
                shell.run(line)
            for line in ("conf t", "hostname unsaved", "end"):
                shell.run(line)
            self.assertEqual(shell.prompt, "unsaved#")
            self.assertEqual(Switch(store.read_text()).hostname, "saved")

    def test_lines_that_differ_without_a_change_are_no_unsaved_change(self):
        tasks = yaml.safe_load((ROOT / "automation/write/_persist.yml").read_text(encoding="utf-8"))
        compare = next(t for t in tasks if t["name"] == "Compare running and startup configuration")
        ignored = compare["block"][0]["cisco.ios.ios_config"]["diff_ignore_lines"]

        def compared(text):  # as ansible.netcommon does it
            lines = [line.strip() for line in contract.configuration(text)]
            return [line for line in lines if not any(re.match(pattern, line) for pattern in ignored)]

        certificate = (
            "crypto pki certificate chain TP-1\n certificate self-signed 01 nvram:IOS-Self-Sig#1.cer\n"
        )
        seed = SEED.replace("ntp server", "ntp clock-period 17179869\nntp server", 1)
        run = Shell(Switch(seed.replace("ip access-list", certificate + "!\nip access-list", 1))).run
        running, startup = run("show running-config"), run("show startup-config")
        for line in ("ntp clock-period 17179870\n", " certificate self-signed 01\n", "  0B0500\n"):
            self.assertIn(line, running)
            self.assertNotIn(line, startup)
        self.assertEqual(compared(running), compared(startup))
        for line in ("configure terminal", "ntp server 192.0.2.99", "end"):
            run(line)
        self.assertNotEqual(compared(run("show running-config")), compared(startup))
        run("write memory")
        self.assertIn("nvram:IOS-Self-Sig#1.cer\n", run("show startup-config"))
        self.assertEqual(compared(run("show running-config")), compared(run("show startup-config")))

    def test_a_read_only_account_reads_everything_and_changes_nothing(self):
        shell = Shell(self.switch, "netops-ro", write=False)
        for command in ("configure terminal", "write memory", "copy running-config startup-config"):
            self.assertIn("Command authorization failed", shell.run(command))
        self.assertEqual(shell.prompt, "lab-ios1#")
        self.assertIn("hostname lab-ios1", shell.run("show running-config"))

    def test_abbreviations_errors_and_filters(self):
        run = self.shell.run
        self.assertEqual(run("sh run | sec ^hostname"), "hostname lab-ios1\n")
        self.assertIn("Ambiguous", run("sh v"))
        run("conf t")
        run("int gi 1/0/20")
        self.assertEqual(self.shell.prompt, "lab-ios1(config-if)#")
        caret, message = run("switchport acess vlan 10").splitlines()
        self.assertEqual(caret.index("^"), len("lab-ios1(config-if)#switchport "))
        self.assertIn("% Invalid input", message)
        self.assertIn("% Invalid input", run("interface GigabitEthernet9/0/1"))
        self.assertIn("Creating vlan 77", run("sw acc vl 77"))
        run("exit")
        run("no int vlan 10")
        self.assertIn("77", run("do show vlan brief | include Gi1/0/20"))
        self.assertNotIn("interface Vlan10", run("do sh run"))

    def test_access_lists_print_sequence_numbers(self):
        for line in ("conf t", "ip access-list standard SNMP-ACL", "no 20", "permit host 192.0.2.9"):
            self.assertEqual(self.shell.run(line).count("%"), 0)
        shown = self.shell.run("do show running-config | section access-list")
        self.assertEqual(
            shown,
            "ip access-list standard SNMP-ACL\n 10 permit 192.0.2.50\n 30 deny   any log\n"
            " 40 permit 192.0.2.9\n",
        )

    def test_a_terminal_pages_until_told_not_to_and_answers_the_save_prompt(self):
        out = []
        terminal = Terminal(self.shell, out.append)
        terminal.feed("show running-config\r")
        self.assertTrue("".join(out).endswith(" --More-- "))
        terminal.feed("q")
        self.assertTrue("".join(out).endswith("lab-ios1#"))
        out.clear()
        terminal.feed("terminal length 0\rshow running-config\r")
        self.assertNotIn("--More--", "".join(out))
        out.clear()
        terminal.feed("copy running-config startup-config\r\r")
        self.assertIn("Destination filename [startup-config]? ", "".join(out))
        self.assertTrue("".join(out).endswith("[OK]\r\nlab-ios1#"))


if __name__ == "__main__":
    unittest.main()
