import tempfile
import unittest
from pathlib import Path
from shutil import copytree

import yaml

from netops import Refused, standard
from netops_inventory.model import Device
from tools.setup import starting
from tools.setup.services import Stopped

EXAMPLE = Path(__file__).resolve().parent / "example"
RUNNING = """hostname access-01
!
ntp server 192.0.2.10
ntp server 192.0.2.11
!
ip domain-name example.net
clock timezone CET 1 0
line vty 0 4
 transport input ssh
 exec-timeout 10 0
username ops secret <secret hidden>
"""


def switch(name, site="hq"):
    return Device(name, "192.0.2.1", "ios", site, "access", "C9300-48P", None)


def said(model="C9300-48P"):
    return {"model": model}


class Copy(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        copytree(EXAMPLE / "standards", self.root / "standards")

    def write(self, path, text):
        file = self.root / path
        file.write_text(text, encoding="utf-8")


class NewBlock(Copy):
    def draft(self, name, starts, absent=False, config=RUNNING):
        files = standard.draft(self.root, "ios", name, starts, config, absent)
        for path, text in files.items():
            self.write(path, text)
        return files

    def block(self, name, **configs):
        devices = [switch(host.replace("_", "-")) for host in configs]
        texts = {host.replace("_", "-"): text for host, text in configs.items()}
        found = standard.compare(self.root, devices, texts, {host: said() for host in texts})
        return found["blocks"][f"ios/{name}"]

    def test_the_switch_it_was_copied_from_meets_it_and_others_are_compared(self):
        self.draft("domain", "ip domain-name")
        found = self.block(
            "domain", access_01=RUNNING, access_02="hostname access-02\nip domain-name old.example\n"
        )
        self.assertEqual((found["same"], found["different"]), (1, 1))
        self.assertEqual(
            found["lines"],
            {
                "missing: ip domain-name example.net": ["access-02"],
                "not in the standard: ip domain-name old.example": ["access-02"],
            },
        )

    def test_a_block_brings_its_indented_lines(self):
        files = self.draft("vty", "line vty")
        self.assertEqual(
            files["standards/configlets/ios/vty.j2"],
            "line vty 0 4\n transport input ssh\n exec-timeout 10 0\n",
        )
        self.assertEqual(self.block("vty", access_01=RUNNING)["different"], 0)

    def test_what_no_template_covers_is_counted_by_topic(self):
        port = "interface GigabitEthernet1/0/1\n description desk\n switchport mode access\n authentication port-control auto\n dot1x pae authenticator\n"
        texts = {
            "access-01": RUNNING + port,
            "access-02": "hostname access-02\nip domain-name x.example\n",
        }
        devices = [switch(name) for name in texts]
        found = standard.compare(self.root, devices, texts, {name: said() for name in texts})
        topics = {row["starts"]: (row["switches"], row["lines"]) for row in found["not_covered"]}
        self.assertEqual(topics["ip domain-name"], (2, 2))
        self.assertEqual(topics["line vty"], (1, 3))
        self.assertEqual(topics["(port) dot1x"], (1, 1))
        self.assertFalse({"hostname access-01", "ntp server", "(port) description"} & topics.keys())
        self.assertEqual(
            found["not_covered"][0]["starts"], "ip domain-name", "what most switches have comes first"
        )
        before = found["covered"]["ios"]
        self.draft("domain", "ip domain-name")
        after = standard.compare(self.root, devices, texts, {name: said() for name in texts})
        self.assertNotIn("ip domain-name", {row["starts"] for row in after["not_covered"]})
        self.assertGreater(after["covered"]["ios"], before)

    def test_lines_no_switch_may_have(self):
        self.draft("no_http", "ip http server", absent=True)
        found = self.block("no_http", access_01=RUNNING, access_02=RUNNING + "ip http server\n")
        self.assertEqual((found["same"], found["different"]), (1, 1))
        self.assertEqual(found["lines"], {"not in the standard: ip http server": ["access-02"]})

    def test_only_whole_words_count_as_the_beginning(self):
        self.draft("domain", "ip domain-name", config="ip domain-name a\nip domain-names b\n")
        self.assertEqual(
            (self.root / "standards/configlets/ios/domain.j2").read_text(encoding="utf-8"),
            "ip domain-name a\n",
        )

    def test_text_that_looks_like_a_template_stays_text(self):
        text = "hostname access-01\nalias exec x show {{ y }}\n"
        self.draft("alias", "alias exec", config=text)
        self.assertEqual(self.block("alias", access_01=text)["different"], 0)

    def test_comments_and_other_blocks_stay_as_they_are(self):
        path = "standards/platforms/ios.yml"
        old = (self.root / path).read_text(encoding="utf-8")
        new = self.draft("clock", "clock timezone")[path]
        self.assertEqual(len(new.splitlines()), len(old.splitlines()) + 1)
        self.assertLessEqual({line for line in old.splitlines() if "#" in line}, set(new.splitlines()))
        again = self.draft("vty", "line vty")[path]
        self.assertEqual(yaml.safe_load(again)["standard"]["order"][-2:], ["clock", "vty"])

    def test_refusals_say_why(self):
        for name, starts, reason in (
            ("ntp", "ntp server", "already has a block ntp"),
            ("time", "ntp server", "already belongs to the block ntp"),
            ("Time", "clock timezone", "small letters"),
            ("clock", "clock summer-time", "no line that starts with"),
            ("users", "username ops", "holds a password"),
        ):
            with self.subTest(name), self.assertRaisesRegex(Refused, reason):
                self.draft(name, starts)


class WhichFileApplies(Copy):
    def line(self, model, site="hq", role="access"):
        device = standard.record("sw", "ios", site, role, model)
        values = standard.values(self.root, "ios", site, role)
        values["standard"]["order"] = ["ntp"]
        return standard.render(self.root, device, values).strip()

    def test_the_most_specific_model_file_wins(self):
        for name in ("c9300", "c9300-48p"):
            self.write(f"standards/configlets/ios/ntp.{name}.j2", f"ntp server {name}\n")
        self.write("standards/configlets/ios/ntp.j2", "ntp server any\n")
        for model, wanted in (
            ("C9300-48P", "c9300-48p"),
            ("C9300-24T", "c9300"),
            ("C9300L-48P-4G", "any"),  # another family, not a longer name of the same one
            ("WS-C2960X-48FPD-L", "any"),
        ):
            with self.subTest(model):
                self.assertEqual(self.line(model), f"ntp server {wanted}")

    def test_role_beats_site_beats_company(self):
        def servers(name):
            return f"ntp: {{servers: [{name}]}}\n"

        self.write("standards/contexts/site-pier.yml", servers("site"))
        self.write("standards/contexts/role-core.yml", servers("role"))
        self.assertEqual(self.line("X", "pier"), "ntp server site")
        self.assertEqual(self.line("X", "pier", "core"), "ntp server role")

    def test_a_file_name_nobody_would_find_is_refused(self):
        self.write("standards/contexts/pier.yml", "{}")
        with self.assertRaisesRegex(ValueError, "site-SITE.yml"):
            standard.contexts(self.root)


class Starting(unittest.TestCase):
    def test_every_password_is_filled_in_or_named(self):
        text = "username a secret <secret local-admin>\n key <secret tacacs>\n"
        with self.assertRaisesRegex(Stopped, r"template-password tacacs$"):
            starting.filled(text, {"local-admin": "x"})
        filled = starting.filled(text, {"local-admin": r"a\1", "tacacs": "b", "other": "c"})
        self.assertEqual(filled, "username a secret a\\1\n key b\n")


if __name__ == "__main__":
    unittest.main()
