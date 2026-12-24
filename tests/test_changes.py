import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from netops import oxidized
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


if __name__ == "__main__":
    unittest.main()
