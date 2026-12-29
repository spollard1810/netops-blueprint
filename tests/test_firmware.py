"""Firmware: which version is wanted, what is refused, and what the playbook is told to do."""

import tempfile
import unittest
from contextlib import chdir
from hashlib import sha512
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_intent import EOS_INFO, LEAF, reviewed_window

from netops import Refused, firmware
from netops_inventory import firmware as chosen
from netops_inventory.model import Facts

IMAGE = b"x" * 1000
RULE = {"version": "17.12.4", "file": "cat9k.bin", "sha512": sha512(IMAGE).hexdigest()}
RULES = {"C9300": RULE, "C9300L": RULE | {"version": "17.9.5"}}
FACTS = Facts("C9300-48P", "SN1", "17.09.05")
OLD_INFO = (
    "Cisco IOS Software, C2960X Software (C2960X-UNIVERSALK9-M), Version 15.2(7)E8\n"
    'System image file is "flash:/c2960x.E8.bin"\n'
    "Switch Ports Model              SW Version            SW Image\n"
    "------ ----- -----              ----------            ----------\n"
    "*    1 52    WS-C2960X-48FPD-L  15.2(7)E8             C2960X-UNIVERSALK9-M\n"
)
INFO = """Cisco IOS XE Software, Version 17.09.05
Switch Ports Model              SW Version        SW Image              Mode
------ ----- -----              ----------        ----------            ----
*    1 65    C9300-48P          17.09.05          CAT9K_IOSXE           INSTALL
"""
FLASH = """Directory of flash:/

   11  -rw-             1200  Jan 1 2026 00:00:00 +00:00  old.bin
{}
11353194496 bytes total ({} bytes free)
"""
THERE = "   12  -rw-             1000  Jan 1 2026 00:00:00 +00:00  cat9k.bin"


class Firmware(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Path(folder.name)
        (self.store / "cat9k.bin").write_bytes(IMAGE)

    def plan(
        self,
        step,
        *,
        platform="ios",
        facts=FACTS,
        info=INFO,
        flash="",
        free=9999,
        scp=True,
        config="",
        rules=RULES,
        **more,
    ):
        config += "ip scp server enable\n" if scp else ""
        listing = FLASH.format(flash, free)
        return firmware.plan(
            platform, facts, config, info, listing, rules, step, store=self.store, **more
        )

    def test_the_longest_model_name_counts_and_versions_compare_as_numbers(self):
        self.assertEqual(chosen.wanted(RULES, "C9300L-24T")["version"], "17.9.5")
        self.assertIsNone(chosen.wanted(RULES, "WS-C2960X-48FPD-L"))
        self.assertTrue(chosen.same("17.12.04", "17.12.4") and chosen.same("4.32.2F", "4.32.2"))
        self.assertFalse(chosen.same("15.2(7)E8", "15.2(7)E10"))

    def test_the_file_is_checked_when_it_is_read(self):
        path = self.store / "firmware.yml"
        self.assertEqual(chosen.rules(path), {})
        path.write_text("C9300: {version: 17.12.4, file: ../etc/passwd, sha512: x}\n")
        with self.assertRaisesRegex(ValueError, "C9300 needs version, file and its sha512"):
            chosen.rules(path)
        rule = f"{{version: 17.12.4, file: cat9k.bin, sha512: {'a' * 128}, older: %s}}"
        path.write_text(f"C9300: {rule % 'true'}\n")
        self.assertIs(chosen.rules(path)["C9300"]["older"], True)
        path.write_text(f"C9300: {rule % 'maybe'}\n")
        with self.assertRaisesRegex(ValueError, "at most `older: true`"):
            chosen.rules(path)

    def test_copy_then_install_then_nothing(self):
        first = self.plan("copy")
        self.assertEqual((first["write"]["bring"], len(first["changes"][0]["lines"])), (True, 1))
        self.assertEqual(self.plan("copy", flash=THERE)["changes"], [])
        second = self.plan("install", flash=THERE)
        self.assertEqual((second["write"]["bring"], second["write"]["mode"]), (False, "install"))
        self.assertIn("goes back to 17.09.05 by itself", second["send"])
        new = Facts("C9300-48P", "SN1", "17.12.04")
        self.assertEqual(self.plan("install", facts=new)["changes"], [])

    def test_the_result_is_checked(self):
        self.assertTrue(self.plan("copy", verify=True)["changes"], "not on flash")
        self.assertFalse(self.plan("copy", flash=THERE, verify=True)["changes"])
        self.assertTrue(
            self.plan("install", flash=THERE, verify=True)["changes"], "still the old version"
        )

    def test_a_switch_that_cannot_go_back_says_so(self):
        plan = self.plan("install", info=OLD_INFO, config="boot system flash:old.bin\n")
        self.assertEqual(plan["write"]["mode"], "boot")
        self.assertIn("cannot go back by itself", plan["send"])
        self.assertEqual(self.plan("copy", info=OLD_INFO)["write"]["boot"], [])

    def test_the_new_image_goes_first_and_what_was_there_stays_behind_it(self):
        c4500 = Facts("WS-C4500X-32", "SN1", "15.2(4)E10"), {"WS-C4500": RULE}
        c2960 = Facts("WS-C2960X-48FPD-L", "SN1", "15.2(7)E8"), {"WS-C2960X": RULE}
        new, a, b = (f"boot system flash:{name}" for name in ("cat9k.bin", "a.bin", "b.bin"))
        for (facts, rules), have, send, starts, back in (
            (c4500, [a, b], ["no boot system", new, a, b], [new, a, b], ["no boot system", a, b]),
            (c4500, [a, new], ["no boot system", new, a], [new, a], ["no boot system", a, new]),
            (c4500, [new, a], [], [new, a], []),
            (c2960, [f"{a};flash:b.bin"], [f"{new};flash:a.bin;flash:b.bin"], None, None),
            (
                c2960,
                ["boot system switch all flash:a.bin"],
                ["boot system switch all flash:cat9k.bin;flash:a.bin"],
                None,
                None,
            ),
        ):
            # A switch may show a path with a slash.
            config = "".join(f"{line.replace('flash:', 'flash:/')}\n" for line in have)
            plan = self.plan("install", facts=facts, rules=rules, info=OLD_INFO, config=config)
            write = plan["write"]
            with self.subTest(facts.model, have=have):
                self.assertEqual((write["boot"], write["started"]), (send, have))
                self.assertEqual(write["starts"], send if starts is None else starts)
                self.assertEqual(write["back"], have if back is None else back)
                # The approval is about each of them, and the plan shows them.
                for line in send:
                    self.assertIn(line, plan["changes"][0]["lines"])
                    self.assertIn(f"{line}\n", plan["send"])

    def test_a_catalyst_that_does_not_show_what_it_starts_from_is_left_alone(self):
        for model in ("WS-C2960X-48FPD-L", "WS-C4500X-32"):
            old = {"facts": Facts(model, "SN1", "15.2(7)E8"), "rules": {model: RULE}, "info": OLD_INFO}
            with self.subTest(model), self.assertRaisesRegex(Refused, "shows no `boot system` line"):
                self.plan("install", **old)
            self.assertTrue(self.plan("copy", **old)["changes"])

    def test_an_arista_names_only_one_image(self):
        config = "! Command: show running-config\n!\n! boot system flash:/old.swi\n!\nhostname a\n"
        facts = Facts("DCS-7050", "SN1", "4.30.1F")
        plan = self.plan(
            "install", platform="eos", facts=facts, rules={"DCS-7050": RULE}, info="", config=config
        )
        lines = plan["changes"][0]["lines"]
        self.assertIn("no boot system flash:old.swi", lines)
        self.assertIn("boot system flash:cat9k.bin", lines)
        self.assertEqual(plan["write"]["boot"], ["boot system flash:cat9k.bin"])
        self.assertEqual(plan["write"]["back"], ["boot system flash:old.swi"])
        self.assertEqual(plan["rollback"][0]["lines"], plan["write"]["back"])

    def test_a_newer_version_stays_unless_the_rule_wants_the_older_one(self):
        newer = Facts("C9300-48P", "SN1", "17.15.01")
        for step in ("copy", "install"):
            with self.subTest(step), self.assertRaisesRegex(Refused, "newer than 17.12.4"):
                self.plan(step, facts=newer)
        older = {"C9300": RULE | {"older": True}}
        self.assertTrue(self.plan("copy", facts=newer, rules=older)["changes"])
        said = {"a": {"model": "C9300-48P", "firmware": "17.15.01"}}
        for rules, where in ((RULES, "newer"), (older, "other_version")):
            found = firmware.report([SimpleNamespace(name="a", platform="ios")], said, rules)
            self.assertEqual([row["device"] for row in found[where]], ["a"])

    def test_refusals(self):
        for why, more in (
            ("remove old images", {"free": 1000}),
            ("ip scp server enable", {"scp": False}),
            ("bundle mode", {"info": INFO.replace("INSTALL", "BUNDLE")}),
            ("a stack", {"info": OLD_INFO + OLD_INFO.splitlines()[-1].replace("*    1", "     2")}),
            ("no firmware is chosen for X", {"facts": Facts("X", "1", "1")}),
        ):
            with self.subTest(why), self.assertRaisesRegex(Refused, why):
                self.plan("copy", **more)
        (self.store / "cat9k.bin").write_bytes(b"other")
        with self.assertRaisesRegex(Refused, "damaged or another file"):
            self.plan("copy")
        (self.store / "cat9k.bin").unlink()
        with self.assertRaisesRegex(Refused, "not in state/firmware"):
            self.plan("copy")


@patch.object(firmware, "stored", return_value=len(IMAGE))
@patch("netops.backup.save", return_value="a" * 40)
class Push(unittest.TestCase):
    """The same gate as every push: firmware.push, with an Arista switch."""

    RULES = {"DCS-7050": {"version": "4.33.1F", "file": "eos.swi", "sha512": RULE["sha512"]}}
    RAW = {
        "info": EOS_INFO,
        "hardware": "Directory of flash:/\n\n11353194496 bytes total (5000000 bytes free)\n",
        "config": "hostname leaf-01\nend\n",
    }

    def setUp(self):
        self.window = reviewed_window(self)

    def push(self, approval=None, raw=RAW):
        return firmware.push(LEAF, raw, "copy", approval, rules=self.RULES)

    def test_sending_needs_the_open_window_of_this_switch(self, save, stored):
        row = self.window.read_text(encoding="utf-8")
        self.window.unlink()
        preview = self.push()
        with self.assertRaisesRegex(Refused, "no reviewed change window"):
            self.push(preview["sha256"])
        for text, why in (
            ("[]\n", "no reviewed change window"),
            (row.replace("LAB1004", "OTHER"), "is for the switch with serial OTHER"),
            (row.replace("9999-01-01", "2000-01-02"), "outside change window"),
        ):
            self.window.write_text(text, encoding="utf-8")
            with self.subTest(text), self.assertRaisesRegex(Refused, why):
                self.push(preview["sha256"])
        save.assert_not_called()
        self.window.write_text(row, encoding="utf-8")
        with self.assertRaisesRegex(Refused, "plan again"):
            self.push(preview["sha256"])
        plan = self.push()
        self.assertEqual(self.push(plan["sha256"])["backup"], "a" * 40)

    def test_a_switch_cloudvision_manages_gets_no_firmware(self, save, stored):
        agent = "daemon TerminAttr\n   exec /usr/bin/TerminAttr -cvaddr=192.0.2.9:9910\n"
        raw = self.RAW | {"config": agent + self.RAW["config"]}
        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            Path("inventory").mkdir()
            Path("inventory/onboarding.yml").write_text(
                "management_networks: [192.0.2.0/24]\ncloudvision_exceptions: {leaf-01: 9999-01-01}\n"
            )
            for approval in (None, "0" * 64):
                with (
                    self.subTest(approval=approval),
                    self.assertRaisesRegex(Refused, "CloudVision manages"),
                ):
                    self.push(approval, raw)
        save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
