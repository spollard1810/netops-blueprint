"""Firmware: which version is wanted, what is refused, and what the playbook is told to do."""

import tempfile
import unittest
from hashlib import sha512
from pathlib import Path

from netops import Refused, firmware
from netops_inventory import firmware as chosen
from netops_inventory.model import Facts

IMAGE = b"x" * 1000
RULE = {"version": "17.12.4", "file": "cat9k.bin", "sha512": sha512(IMAGE).hexdigest()}
RULES = {"C9300": RULE, "C9300L": RULE | {"version": "17.9.5"}}
FACTS = Facts("C9300-48P", "SN1", "17.09.05")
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
        self, step, *, platform="ios", facts=FACTS, info=INFO, flash="", free=9999, scp=True, **more
    ):
        config = "ip scp server enable\n" if scp else ""
        listing = FLASH.format(flash, free)
        return firmware.plan(
            platform, facts, config, info, listing, RULES, step, store=self.store, **more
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
        old = "Cisco IOS Software, C2960X Software (C2960X-UNIVERSALK9-M), Version 15.2(7)E8\n"
        plan = self.plan("install", info=old)
        self.assertEqual(plan["write"]["mode"], "boot")
        self.assertIn("cannot go back by itself", plan["send"])

    def test_refusals(self):
        for why, more in (
            ("remove old images", {"free": 1000}),
            ("ip scp server enable", {"scp": False}),
            ("bundle mode", {"info": INFO.replace("INSTALL", "BUNDLE")}),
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


if __name__ == "__main__":
    unittest.main()
