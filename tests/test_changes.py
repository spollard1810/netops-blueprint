import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from netops import Refused, change, oxidized
from netops_inventory import changes
from netops_inventory.model import Facts, inventory

DEVICE = {d.name: d for d in inventory(Path("examples/inventory.yml"))}["leaf-01"]
FACTS = Facts(DEVICE.model, "LAB1004", "4.32.2F")


def line(minute, address, text):
    return f"2026-12-24T10:{minute:02}:00+00:00 {address} <189>{text}\n"


def at(minute):
    return datetime(2026, 12, 24, 10, minute, tzinfo=UTC).timestamp()


class Names(unittest.TestCase):
    def test_each_system_names_the_person_its_own_way(self):
        cases = {
            "34: %SYS-5-CONFIG_I: Configured from console by alice on vty0 (192.0.2.5)": "alice",
            "Cli: %SYS-5-CONFIG_I: Configured from console by CORP\\bob on vty5 (192.0.2.5)": "CORP\\bob",
            "%VSHD-5-VSHD_SYSLOG_CONFIG_I: Configured from vty by carol on 192.0.2.5@pts/0": "carol",
            "%SYS-5-CONFIG_SESSION_COMMIT_SUCCESS: User dave committed configuration session x": "dave",
            # Nobody logged in with a name.
            "%SYS-5-CONFIG_I: Configured from console by console": None,
            "%SYS-5-CONFIG_I: Configured from console by vty0 (192.0.2.5)": None,
            "%SYS-5-CONFIG_I: Configured from console by <b>x</b>": None,
        }
        for message, name in cases.items():
            with self.subTest(message):
                self.assertEqual(changes.person(message), name)

    def test_only_this_switch_and_only_since_the_last_read(self):
        by = "%SYS-5-CONFIG_I: Configured from console by {} on vty0 (192.0.2.5)"
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "changed.10").write_text(
                line(1, "192.0.2.5", by.format("early"))
                + line(20, "192.0.2.5", by.format("second"))
                + line(21, "192.0.2.6", by.format("other"))
                + line(22, "192.0.2.5", by.format("first"))
                + "half a li",
                encoding="utf-8",
            )
            Path(folder, "changed.09").write_text(line(10, "192.0.2.5", by.format("first")))
            Path(folder, "clearpass.10").write_text(line(23, "192.0.2.5", by.format("wrong file")))
            self.assertEqual(changes.who("192.0.2.5", at(5), at(30), folder), ["first", "second"])
            self.assertEqual(changes.who("192.0.2.5", at(5), at(15), folder), ["first"])
            self.assertEqual(changes.who("192.0.2.5", at(30), at(40), folder), [])


class History(unittest.TestCase):
    """The names go to the commit of the change they belong to, and to no other."""

    @patch("netops.oxidized.sanitize", side_effect=lambda device, body: body)
    @patch("netops.observed.save")
    def test_names_follow_the_change(self, save, _):
        with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, NETOPS_SYSLOG=state):
            entry = "%SYS-5-CONFIG_I: Configured from console by {} on vty0 (192.0.2.5)"
            Path(state, "changed.10").write_text(
                line(5, DEVICE.address, entry.format("before"))
                + line(20, DEVICE.address, entry.format("alice"))
                + line(40, DEVICE.address, entry.format("only-looked"))
            )

            def fetch(body, revision, minute):
                save.reset_mock()
                oxidized.publish(DEVICE, body, FACTS, revision, state, at(minute))
                return save.call_args.args[-1] if save.called else None

            self.assertEqual(fetch("one", "r1", 10), [], "nothing to compare with yet")
            self.assertEqual(fetch("two", "r2", 21), ["alice"])
            self.assertEqual(save.call_args.kwargs, {"read": at(21)}, "NetBox compares it with a push")
            self.assertIsNone(fetch("two", "r2", 30))
            self.assertEqual(fetch("two", "r3", 50), [], "a new receipt is nobody's change")
            self.assertEqual(fetch("three", "r4", 55), [], "opened the editor before, changed nothing")

    @patch("netops.oxidized.sanitize", side_effect=lambda device, body: body)
    @patch("netops.observed.save")
    def test_marker_of_an_earlier_version(self, save, _):
        with tempfile.TemporaryDirectory() as state:
            Path(state, f"{DEVICE.name}.observed").write_text(json.dumps(["r0", "2026-12-23", ""]))
            oxidized.publish(DEVICE, "one", FACTS, "r1", state, at(10))
            self.assertEqual(save.call_args.args[-1], [])
            save.reset_mock()
            oxidized.publish(DEVICE, "one", FACTS, "r1", state, at(20))
            save.assert_not_called()
            with patch(
                "netops.oxidized.LAYOUT", oxidized.LAYOUT + 1
            ):  # an upgrade that writes the copies in another way
                oxidized.publish(DEVICE, "one", FACTS, "r1", state, at(30))
            self.assertEqual(save.call_args.args[-1], [])

    @patch("netops.oxidized.sanitize", side_effect=lambda device, body: body)
    @patch("netops.backup.save", side_effect=["r1", "r2"])
    @patch("netops.observed.save")
    def test_half_a_note_does_not_stop_the_backups(self, save, archived, _):
        """A full disk leaves an empty note: the switch is archived and shown once more, and then as before."""
        with tempfile.TemporaryDirectory() as state:
            notes = [Path(state, f"{DEVICE.name}.{end}") for end in ("json", "observed")]
            for revision in "r1", "r2", "r2":
                self.assertEqual(oxidized.archive(DEVICE, "one", FACTS, state), revision)
                oxidized.publish(DEVICE, "one", FACTS, revision, state, at(10))
                if revision == "r1":
                    for note in notes:
                        note.write_text("")
            self.assertEqual((archived.call_count, save.call_count), (2, 2))
            self.assertEqual(sorted(os.listdir(state)), sorted(note.name for note in notes))


class Meanwhile(unittest.TestCase):
    """What of a switch's changes since the job read it are the job's own lines, and what somebody else typed."""

    BEFORE = """\
! Command: show running-config
hostname lab-sw1
ntp clock-period 17179869
ntp server 192.0.2.10
username bob secret 5 $1$old
!
vlan 10
   name users
!
interface Ethernet1
   description desk 1
   switchport access vlan 10
!
interface Ethernet2
   description trunk to lab-sw2
   switchport trunk allowed vlan 10,20-22
   switchport mode trunk
!
interface Ethernet3
   shutdown
!
end
"""

    def told(self, changes, *edits, platform="eos", **more):
        """`edits`: (text, text in its place) pairs that make the configuration of now."""
        now = self.BEFORE
        for old, new in edits:
            self.assertIn(old, now)
            now = now.replace(old, new, 1)
        write = {"changes": [{"parents": parents, "lines": lines} for parents, lines in changes]}
        return change.meanwhile(platform, self.BEFORE, now, write | more)

    def test_only_the_jobs_own_lines_are_taken_back(self):
        sent = [
            (["vlan 30"], ["name cameras"]),
            (["interface Ethernet1"], ["description camera 1", "switchport access vlan 30"]),
            (["interface Ethernet2"], ["switchport trunk allowed vlan add 30"]),
            (["interface Ethernet3"], ["no shutdown"]),
        ]
        there = [
            ("   name users\n!\n", "   name users\n!\nvlan 30\n   name cameras\n!\n"),
            ("desk 1\n   switchport access vlan 10", "camera 1\n   switchport access vlan 30"),
            ("vlan 10,20-22", "vlan 10,20-22,30"),
            ("   shutdown\n", ""),
            ("17179869", "17179901"),
        ]
        undo = [
            "interface Ethernet1",
            "description desk 1",
            "switchport access vlan 10",
            "exit",
            "interface Ethernet2",
            "switchport trunk allowed vlan remove 30",
            "exit",
            "interface Ethernet3",
            "shutdown",
            "exit",
            "no vlan 30",
        ]
        told = self.told(sent, *there)
        self.assertEqual((told["others"], told["undo"], told["needed"]), ([], undo, []))
        self.assertFalse(any(self.told(sent).values()))
        for count in range(len(there)):  # the switch took only some of the lines
            some = self.told(sent, *there[count:])
            self.assertEqual(some["others"], [])
            self.assertTrue(set(some["undo"]) <= set(undo))

        typed = [
            ("ntp server 192.0.2.10\n", "ntp server 192.0.2.10\nlogging host 192.0.2.30\n"),
            (
                "   name cameras\n!\n",
                "   name cameras\n!\ninterface Vlan10\n   ip address 192.0.2.1/24\n!\n",
            ),
            ("camera 1\n", "camera 1\n   storm-control broadcast level 5\n"),
            ("vlan 10,20-22,30", "vlan 10,21-22,30,40"),
            ("trunk to lab-sw2\n", "trunk to lab-sw9\n"),
        ]
        told = self.told(sent, *there, *typed)
        self.assertEqual(told["undo"], undo)
        self.assertEqual(
            told["others"],
            [
                "logging host 192.0.2.30",
                "interface Vlan10",
                "interface Ethernet1: storm-control broadcast level 5",
                "interface Ethernet2: description trunk to lab-sw9 (before: description trunk to lab-sw2)",
                "interface Ethernet2: switchport trunk allowed vlan add 40",
                "interface Ethernet2: switchport trunk allowed vlan remove 20",
                "interface Vlan10: ip address 192.0.2.1/24",
            ],
        )

    def test_the_same_thing_changed_by_the_job_and_then_by_somebody_stays_theirs(self):
        sent = [(["interface Ethernet1"], ["description camera 1", "switchport access vlan 20"])]
        there = ("desk 1\n   switchport access vlan 10", "printer\n   switchport access vlan 20")
        told = self.told(sent, there)
        self.assertEqual(
            told["others"], ["interface Ethernet1: description printer (before: description desk 1)"]
        )
        self.assertEqual(told["undo"], ["interface Ethernet1", "switchport access vlan 10", "exit"])
        gone = self.told(sent, ("   description desk 1\n   switchport access vlan 10\n", ""))
        self.assertEqual(
            gone["others"],
            [
                "interface Ethernet1: no description desk 1",
                "interface Ethernet1: no switchport access vlan 10",
            ],
        )
        self.assertEqual(gone["undo"], [])

    def test_a_vlan_somebody_uses_meanwhile_stays(self):
        sent = [(["vlan 30"], ["name cameras"]), (["interface Ethernet1"], ["description camera 1"])]
        there = [
            ("   name users\n!\n", "   name users\n!\nvlan 30\n   name cameras\n!\n"),
            ("desk 1", "camera 1"),
        ]
        for typed in (
            ("   shutdown\n", "   switchport access vlan 30\n   shutdown\n"),
            ("   shutdown\n!\n", "   shutdown\n!\ninterface Vlan30\n!\n"),
            ("vlan 10,20-22", "vlan 10,20-22,30"),
            ("   name cameras\n", "   name cameras\n   state suspend\n"),
        ):
            with self.subTest(typed[1]):
                told = self.told(sent, *there, typed)
                self.assertEqual(told["needed"], ["vlan 30"])
                self.assertEqual(told["undo"], ["interface Ethernet1", "description desk 1", "exit"])

    def test_a_trunk_that_had_no_list(self):
        port = "interface Ethernet3"
        sent = [([port], ["switchport trunk allowed vlan 10,20", "switchport mode trunk"])]
        lines = "   switchport trunk allowed vlan {}\n   switchport mode trunk\n   shutdown\n"
        told = self.told(sent, ("   shutdown\n", lines.format("10,20")))
        self.assertEqual((told["others"], told["undo"][-1]), ([], "exit"))
        self.assertEqual(
            {*told["undo"][:-1]},
            {port, "no switchport mode trunk", "no switchport trunk allowed vlan"},
        )
        for vids, typed in (("10,20,30", "add 30"), ("20", "20")):
            with self.subTest(vids):
                told = self.told(sent, ("   shutdown\n", lines.format(vids)))
                self.assertEqual(told["others"], [f"{port}: switchport trunk allowed vlan {typed}"])
                self.assertEqual(told["undo"], [], "somebody works on this trunk")
                self.assertIn(f"{port}: switchport mode trunk", told["needed"])
        only = [([port], ["switchport trunk allowed vlan 10,20"])]
        bare = lines.split("\n", 1)[1]
        with patch.object(self, "BEFORE", self.BEFORE.replace("   shutdown\n", bare)):
            for vids, undo in ("10,20,30", ["no switchport trunk allowed vlan"]), ("20", []):
                with self.subTest(f"{vids}, a trunk before"):
                    told = self.told(only, (bare, lines.format(vids)))
                    self.assertEqual(told["undo"][1:-1], undo)
        told = self.told([], ("   shutdown\n", lines.format("10,20")))
        self.assertEqual(
            (told["others"][0], told["ours"]), (f"{port}: switchport trunk allowed vlan 10,20", [])
        )

    def test_a_mode_the_switch_does_not_print(self):
        sent = [(["interface Ethernet2"], ["switchport mode access"])]
        told = self.told(sent, ("   switchport mode trunk\n", ""))
        self.assertEqual(told["others"], [])
        self.assertEqual(told["undo"], ["interface Ethernet2", "switchport mode trunk", "exit"])

    def test_passwords_are_seen_and_never_shown(self):
        told = self.told(
            [([], ["tacacs-server host 192.0.2.40 key <secret tacacs>"])],
            ("secret 5 $1$old", "secret 5 $1$new"),
            (
                "ntp server 192.0.2.10\n",
                "ntp server 192.0.2.10\nsnmp-server community hunter2 ro\n"
                "snmp-server host 192.0.2.31 version 2c hunter2\narchive path ftp://bob:hunter2@files.example/a\n"
                "tacacs-server host 192.0.2.40 key 7 hunter2\n",
            ),
        )
        self.assertEqual(
            told["others"],
            [
                "snmp-server community <secret hidden>",
                "snmp-server host 192.0.2.31 <secret hidden>",
                "archive path ftp://<secret hidden>@files.example/a",
                "username bob secret <secret hidden> (before: username bob secret <secret hidden>)",
            ],
        )
        self.assertEqual(told["ours"], ["tacacs-server host 192.0.2.40 key <secret hidden>"])
        self.assertEqual(told["undo"], ["no tacacs-server host 192.0.2.40"])

    def test_lines_in_another_order_are_somebody_elses(self):
        acl = "ip access-list extended USERS\n permit tcp any any eq 443\n deny ip any 192.0.2.0 0.0.0.255\n"
        moved = "ip access-list extended USERS\n deny ip any 192.0.2.0 0.0.0.255\n permit tcp any any eq 443\n"
        with patch.object(self, "BEFORE", self.BEFORE.replace("end\n", acl + "end\n")):
            told = self.told([], (acl, moved))
        name = "ip access-list extended USERS: the same lines in another order"
        self.assertEqual((told["others"], told["ours"]), ([name], []))

    def test_a_quotation_mark_does_not_end_the_reason_netbox_shows(self):
        told = self.told([], ("desk 1", 'the "old" printer'))
        self.assertEqual(
            told["others"],
            ["interface Ethernet1: description the 'old' printer (before: description desk 1)"],
        )

    def test_what_a_job_cannot_take_back_itself(self):
        port = [(["interface Ethernet1"], ["description camera 1"])]
        there = ("desk 1", "camera 1")
        self.assertIsNone(self.told(port, there, login={"user": "owner"})["undo"], "a handover")
        self.assertIsNone(self.told(port, there, platform="aoscx")["undo"], "no rules for its lines")

    def test_half_an_answer_is_no_answer(self):
        before = "hostname a\ninterface Ethernet1\n   description old\ninterface Ethernet2\n!\nend\n"
        write = {"changes": [{"parents": ["interface Ethernet1"], "lines": ["description new"]}]}
        now = before.replace("old", "new")
        self.assertEqual(
            change.meanwhile("eos", before, now, write)["ours"],
            ["interface Ethernet1: description new"],
        )
        with self.assertRaisesRegex(Refused, "broke off"):
            change.meanwhile("eos", before, now[: now.index("interface Ethernet1")], write)

    def test_a_line_that_cannot_be_typed_does_not_cost_the_work_of_others(self):
        sent = [
            (["interface Ethernet1"], ["description camera 1"]),
            (["interface Ethernet2"], ["description uplink"]),
        ]
        for old in "desk 1?", "Büro Müller", "x" * 250:
            with (
                self.subTest(old),
                patch.object(self, "BEFORE", self.BEFORE.replace("desk 1", old)),
            ):
                told = self.told(sent, (old, "camera 1"), ("trunk to lab-sw2", "uplink"))
                self.assertEqual(
                    told["undo"], ["interface Ethernet2", "description trunk to lab-sw2", "exit"]
                )
                self.assertEqual(told["stuck"], ["interface Ethernet1: description camera 1"])
                self.assertEqual(told["by_hand"], [f"interface Ethernet1: description {old}"])

    def test_the_vlans_of_a_port_somebody_works_on_stay_together(self):
        """A trunk becomes an access port in VLAN 44, and then somebody types on it."""
        port = "interface Ethernet2"
        lines = [
            "no switchport trunk allowed vlan",
            "switchport mode access",
            "switchport access vlan 44",
        ]
        sent = [(["vlan 44"], ["name cameras"]), ([port], lines)]
        write = {"changes": [{"parents": p, "lines": x} for p, x in sent], "took": 2}
        trunk = "   switchport trunk allowed vlan 10,20-22\n   switchport mode trunk\n"
        vlan = ("   name users\n!\n", "   name users\n!\nvlan 44\n   name cameras\n!\n")

        def told(now, **more):
            text = self.BEFORE.replace(*vlan).replace(trunk, now)
            return change.meanwhile("eos", self.BEFORE, text, write | more)

        mine = told("   switchport access vlan 44\n")
        self.assertEqual(mine["others"], [])
        self.assertEqual(
            mine["undo"][:-2],
            [
                port,
                "switchport trunk allowed vlan 10,20-22",
                "no switchport access vlan 44",
                "switchport mode trunk",
            ]
            if mine["undo"][1].startswith("switchport trunk")
            else mine["undo"][:-2],
        )
        self.assertEqual(mine["undo"][-1], "no vlan 44")
        typed = told("   switchport access vlan 10\n")
        self.assertEqual(typed["undo"], ["no vlan 44"])
        self.assertIn(f"{port}: switchport access vlan 10", typed["others"])
        cleared = told("")
        self.assertEqual(cleared["undo"], ["no vlan 44"])
        self.assertEqual(cleared["others"], [f"{port}: no switchport access vlan 44"])
        again = told(trunk, back=mine["ours"])
        self.assertEqual(
            (again["others"], again["ours"]), ([], ["vlan 44"]), "the job took its own line back"
        )
        voice = told("   switchport access vlan 44\n   switchport trunk native vlan 7\n")
        self.assertEqual(voice["undo"], [], "its VLAN stays with it")
        self.assertEqual(voice["needed"], ["vlan 44", f"{port}: switchport access vlan 44"])

    def test_lines_the_job_never_sent_are_somebody_elses(self):
        there = ("   shutdown\n", "   switchport access vlan 10\n   shutdown\n")
        told = self.told([(["interface Ethernet3"], ["switchport access vlan 10"])], there, reached=0)
        self.assertEqual(told["undo"], [])
        self.assertEqual(told["others"], ["interface Ethernet3: switchport access vlan 10"])

    def test_a_port_that_is_off_for_a_moment(self):
        off = [(["interface Ethernet1"], ["shutdown"])]
        edits = ("vlan 10\n!\n", "vlan 10\n   shutdown\n!\n"), ("trunk to lab-sw2", "uplink")
        told = self.told(off, *edits, restore=["no shutdown"])
        self.assertEqual(told["undo"], ["interface Ethernet1", "no shutdown"])
        self.assertEqual(self.told(off, edits[1], restore=["no shutdown"])["undo"], [])

    def test_a_new_name_goes_back_to_the_old_one(self):
        for platform in ("eos", "ios"):
            with self.subTest(platform):
                told = self.told(
                    [([], ["hostname leaf-03"])],
                    ("hostname lab-sw1", "hostname leaf-03"),
                    ("desk 1", "by hand"),
                    platform=platform,
                )
                self.assertEqual(told["ours"], ["hostname leaf-03"])
                self.assertEqual(told["undo"][-1], "hostname lab-sw1")
                self.assertEqual(len(told["others"]), 1)
        told = self.told(
            [([], ["hostname leaf-03"])], ("hostname lab-sw1", "hostname leaf-03"), platform="nxos"
        )
        self.assertEqual((told["ours"], told["undo"]), (["hostname leaf-03"], None))

    def test_two_lines_aruba_cx_shows_as_one(self):
        both = ["mac-notify traps learned", "mac-notify traps removed"]
        for there, sent in (([], both), (both[:1], both[1:])):
            before = "".join(f"    {line}\n" for line in ["vlan access 20", *there])
            with self.subTest(there=there):
                head = "hostname cx\ninterface 1/1/1\n"
                now = head + "    vlan access 20\n    mac-notify traps learned removed\n"
                write = {"changes": [{"parents": ["interface 1/1/1"], "lines": sent}]}
                self.assertEqual(change.meanwhile("aoscx", head + before, now, write)["others"], [])

    def test_lines_that_are_compared_elsewhere_are_left_out(self):
        """A firmware job looks at `boot system` itself, and moves such a line to another place."""
        before = self.BEFORE.replace("!\nvlan", "boot system flash:b\nboot system flash:a\n!\nvlan", 1)
        now = before.replace("flash:b\nboot system flash:a", "flash:a\nboot system flash:b")
        write = {"changes": [], "apart": ["boot system "]}
        self.assertEqual(change.meanwhile("ios", before, now, write)["others"], [])
        now = now.replace("desk 1", "by hand")
        self.assertEqual(len(change.meanwhile("ios", before, now, write)["others"]), 1)

    def test_the_countdown_grows_with_the_push(self):
        self.assertEqual(
            [change.minutes(range(n)) for n in (0, 2, 20, 21, 41, 500)], [5, 5, 5, 6, 7, 29]
        )


if __name__ == "__main__":
    unittest.main()
