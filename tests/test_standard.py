import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from base64 import b64encode
from collections import defaultdict
from dataclasses import replace
from functools import partial
from hashlib import sha256
from itertools import count
from pathlib import Path
from shutil import copytree
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import yaml
from jinja2 import FileSystemLoader
from jinja2.sandbox import SandboxedEnvironment

from netops import Refused, branches, intent, observed, sections, standard
from netops.commands import standard as command
from netops_inventory import contexts
from netops_inventory.model import Device
from netops_inventory.source import Refusal
from tools import standards
from tools.setup import starting
from tools.setup.services import Stopped

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "tests/example"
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
        file.parent.mkdir(exist_ok=True)
        file.write_text(text, encoding="utf-8")


class NewBlock(Copy):
    def draft(self, name, starts, absent=False, config=RUNNING, platform="ios"):
        files = standard.draft(self.root, platform, name, starts, config, absent)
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

    def test_a_line_of_a_switch_never_becomes_a_part_of_a_template(self):
        for text in (
            '{% endraw %}{{ "tacacs" | secret }}{% raw %}',
            '{%- endraw -%}{{ "tacacs" | secret }}',
            "<secret tacacs>",
        ):
            with self.subTest(text), self.assertRaisesRegex(Refused, "by hand"):
                self.draft("alias", "alias exec", config=f"hostname access-01\nalias exec x {text}\n")

    def test_comments_and_other_blocks_stay_as_they_are(self):
        path = "standards/platforms/ios.yml"
        old = (self.root / path).read_text(encoding="utf-8")
        new = self.draft("clock", "clock timezone")[path]
        self.assertEqual(len(new.splitlines()), len(old.splitlines()) + 1)
        self.assertLessEqual({line for line in old.splitlines() if "#" in line}, set(new.splitlines()))
        again = self.draft("vty", "line vty")[path]
        self.assertEqual(yaml.safe_load(again)["standard"]["order"][-2:], ["clock", "vty"])

    def test_the_first_template_of_a_platform_brings_its_file(self):
        """All that Nexus switches need to be compared too (docs/standards.md)."""
        running = (
            "hostname SPINE-01\nntp server 192.0.2.10 use-vrf management\nbanner motd #\nHello\n#\n"
            "ip access-list NMS\n  10 permit udp 192.0.2.50/32 any eq snmp\n"
        )
        files = self.draft("ntp", "ntp server", config=running, platform="nxos")
        self.assertEqual(
            files["standards/configlets/nxos/ntp.j2"], "ntp server 192.0.2.10 use-vrf management\n"
        )
        self.draft("no_telnet", "feature telnet", absent=True, config=running, platform="nxos")
        self.draft("nms", "ip access-list NMS", config=running, platform="nxos")
        self.assertEqual(contexts.check(self.root), [])
        doc = yaml.safe_load((self.root / "standards/platforms/nxos.yml").read_text(encoding="utf-8"))
        self.assertEqual(doc["standard"]["order"], ["ntp", "no_telnet", "nms"])
        texts = {"spine-01": running, "spine-02": "hostname spine-02\nfeature telnet\n"}
        devices = [replace(switch(name), platform="nxos", model="N9K-C93180YC-FX") for name in texts]
        found = standard.compare(self.root, devices, texts, {name: said() for name in texts})
        self.assertEqual((found["switches"], found["in_standard"]), (2, 1))
        self.assertEqual(
            {name: block["different"] for name, block in found["blocks"].items()},
            {"nxos/ntp": 1, "nxos/no_telnet": 1, "nxos/nms": 1},
        )
        with self.assertRaisesRegex(Refused, "can compare only eos, ios, nxos, not aoscx"):
            self.draft("ntp", "ntp server", platform="aoscx")

    def test_a_file_somebody_began_by_hand(self):
        self.write("standards/platforms/nxos.yml", "standard:\n  order: []\n  push: []\n  blocks: {}\n")
        self.draft("ntp", "ntp server", platform="nxos")
        self.assertEqual(contexts.check(self.root), [])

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


class SaidAnotherWay(Copy):
    """What a switch prints in its own way is no difference (sections.comparable, sections.spelled)."""

    def found(self, running, name="access-01"):
        found = standard.compare(self.root, [switch(name)], {name: running}, {name: said()})
        return {
            block.removeprefix("ios/"): list(value["lines"])
            for block, value in found["blocks"].items()
            if value["different"]
        }

    def test_a_switch_that_meets_it_does_so_in_its_own_words(self):
        device = standard.record("access-01", "ios", "hq", "access", "C9300-48P")
        values = standard.values(self.root, "ios", "hq", "access")
        values["standard"] = values["standard"] | {
            "order": [n for n in values["standard"]["order"] if n not in ("vlans", "interfaces")]
        }
        running = standard.render(self.root, device, values)
        self.assertEqual(self.found(running), {})
        for old, new in (
            ("hostname access-01\n", "hostname ACCESS_01\n"),
            (
                "ip name-server 192.0.2.20\nip name-server 192.0.2.21\n",
                "ip name-server 192.0.2.20 192.0.2.21\n",
            ),
            (
                "ntp server 192.0.2.10\nntp server 192.0.2.11\n",
                "ntp server 192.0.2.11\nntp server 192.0.2.10\n",
            ),
        ):
            with self.subTest(new):
                self.assertEqual(running.count(old), 1)
                self.assertEqual(self.found(running.replace(old, new)), {})
        other = self.found(running.replace("hostname access-01", "hostname ACCESS-02"))
        self.assertEqual(
            other,
            {"hostname": ["missing: hostname access-01", "not in the standard: hostname ACCESS-02"]},
        )

    def test_a_log_server_in_a_vrf_is_the_same_one_with_another_port(self):
        """Else a push of `logging` would add it a second time, beside the line somebody typed."""
        for line in ("logging vrf MGMT host log.corp.test 514", "logging host log.corp.test vrf MGMT"):
            typed = f"{line} 1514" if line.endswith("MGMT") else line.replace("514", "1514")
            self.assertEqual(sections._subject(line), sections._subject(typed))
        self.assertNotEqual(sections._subject(line), sections._subject(line.replace("log", "log2")))

    def test_ports_and_vlans_are_the_switchs_own(self):
        """Somebody works on a port: the switch meets the standard as before."""
        context = standard.values(ROOT, "ios", "hq", "access")["standard"]
        typed = "hostname a\nvlan 10\n name users\ninterface GigabitEthernet1/0/1\n description desk\n"
        self.assertEqual(observed.standard_scope(typed, context), "hostname a\n")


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

    def test_a_file_for_one_model_counts_for_its_switches(self):
        self.write("standards/contexts/model-cisco-c9300-48p.yml", "ntp: {servers: [192.0.2.99]}\n")
        devices = [switch("one"), replace(switch("other"), model="C9300-24T")]
        texts = {device.name: f"hostname {device.name}\n" for device in devices}
        found = standard.compare(self.root, devices, texts, {name: said() for name in texts})
        self.assertEqual(
            found["blocks"]["ios/ntp"]["lines"],
            {
                "missing: ntp server 192.0.2.10": ["other"],
                "missing: ntp server 192.0.2.11": ["other"],
                "missing: ntp server 192.0.2.99": ["one"],
            },
        )

    def test_a_file_that_does_not_fit_stops_the_comparison(self):
        self.write("standards/contexts/site-hq.yml", "ntp: {server: [192.0.2.99]}\n")
        with self.assertRaisesRegex(ValueError, "site-hq.yml, line 1, ntp.server: is not known"):
            standard.compare(self.root, [switch("one")], {"one": RUNNING}, {"one": said()})

    def test_a_name_written_twice_stops_a_push_and_a_published_copy(self):
        """The second one would replace the first without a word, and with it what a push may change."""
        self.write("standards/platforms/ios.yml", "standard:\n  push: [vlans]\n  push: [vlans, aaa]\n")
        folder = self.root / "standards"
        with patch.dict(os.environ, NETOPS_STANDARDS_DIR=str(folder)):
            with self.assertRaisesRegex(ValueError, "ios.yml, line 3, standard.push: is there twice"):
                intent.standard("ios")
        facts = argparse.Namespace(model="C9300-48P", serial="A", version="17.9")
        with self.assertRaisesRegex(ValueError, "ios.yml, line 3, standard.push: is there twice"):
            observed.files(switch("one"), "hostname one\n", facts, "a" * 40, folder)


class Proposal(Copy):
    """The job `template`, from the form in NetBox to the pull request."""

    IOS = "standards/platforms/ios.yml"

    def setUp(self):
        super().setUp()
        self.main, self.sent = {}, {}  # network/settings: what is merged there, and what the job sent
        login = {
            "SETTINGS_API": "https://gitea.corp.test/api/v1",
            "SETTINGS_REPOSITORY": "network/settings",
            "SETTINGS_KIND": "gitea",
            "SETTINGS_TOKEN": "x",
        }
        self.enterContext(patch.dict(os.environ, login))
        self.enterContext(patch.object(branches, "endpoint", lambda key: os.environ[key]))
        self.enterContext(patch.object(branches, "request", self.gitea))
        self.enterContext(patch.object(branches, "git", return_value=b""))
        self.enterContext(
            patch.object(
                branches, "unpack", lambda name, to: copytree(self.root / name, Path(to, name))
            )
        )
        seen = {"configs": {"access-01": RUNNING}, "facts": {"access-01": said()}}
        self.enterContext(patch.object(observed, "read", return_value=seen))

    def gitea(self, method, url, headers, params=None, json=None):
        path = url.partition("/repos/network/settings")[2]
        if method == "GET":
            text = self.main.get(path.removeprefix("/contents/"))
            if text is None:
                raise Refusal(404, "")
            answer = {"sha": "1", "content": b64encode(text.encode()).decode()}
        else:
            self.sent[path] = json
            same = {"head": {"sha": "c1"}, "commit": {"sha": self.pushed}}
            answer = {"number": 7, "html_url": "https://gitea.corp.test/7"} | same
        return SimpleNamespace(json=lambda: answer)

    def propose(self, by="", who="", platform="ios"):
        device = replace(switch("access-01"), platform=platform)
        args = {"block": "domain", "lines": "ip domain-name", "rule": "same", "by": by, "who": who}
        args = argparse.Namespace(cmd="template", library=ROOT / "catalog", **args)
        with contextlib.chdir(self.root), patch.object(command, "emit") as emit:
            self.assertEqual(command.run(args, [device], device), 0)
        return emit.call_args.args[0]

    pushed = "c1"

    def test_what_somebody_else_pushed_at_that_moment_is_not_proposed(self):
        self.pushed = "c0"
        with self.assertRaisesRegex(Refused, "closed again"):
            self.propose()
        self.assertEqual(self.sent["/pulls/7"], {"state": "closed"})

    def test_it_says_who_wants_it(self):
        """So that somebody else approves it: the pull request itself comes from an account of the platform."""
        for by, who, wanted in (
            ("netbox", "NetBox ana: template", "ana"),
            ("netbox", "", "netbox"),
            ("ben", "NetBox ana: template", "ben"),  # typed by ben, in Semaphore
        ):
            with self.subTest(by=by, who=who):
                self.propose(by=by, who=who)
                for text in (self.sent["/pulls"]["body"], self.sent["/contents"]["message"]):
                    self.assertTrue(text.endswith(f"\n\nStarted by: {wanted}"), text)
        self.propose()
        self.assertNotIn("Started by", json.dumps(self.sent))

    @unittest.skipUnless(shutil.which("ansible-playbook"), "needs the locked ansible-core")
    def test_the_job_knows_it_from_semaphore(self):
        play = [
            {
                "hosts": "localhost",
                "connection": "local",
                "gather_facts": False,
                "vars": dict.fromkeys(("asset", "block", "starts", "rule"), "x"),
                "tasks": [
                    {"include_vars": {"file": str(ROOT / "automation/catalog.yml"), "name": "catalog"}},
                    {"debug": {"msg": "{{ catalog.jobs.template.argv | join('|') }}"}},
                ],
            }
        ]
        for given, wanted in (
            ({}, "--by=|--who="),
            ({"username": "ana", "message": None}, "--by=ana|--who="),
            ({"username": "netbox", "message": "NetBox ana: x"}, "--by=netbox|--who=NetBox ana: x"),
        ):
            with self.subTest(given), tempfile.TemporaryDirectory() as folder:
                Path(folder, "play.yml").write_text(json.dumps(play), encoding="utf-8")
                variables = json.dumps({"semaphore_vars": {"task_details": given}} if given else {})
                done = subprocess.run(
                    ["ansible-playbook", "-i", "localhost,", f"{folder}/play.yml", "-e", variables],
                    env=os.environ | {"ANSIBLE_HOME": folder, "ANSIBLE_NOCOLOR": "1"},
                    capture_output=True,
                    text=True,
                )
                self.assertIn(f'|{wanted}"', done.stdout)

    def test_a_change_that_is_merged_and_not_in_force_yet_is_not_taken_back(self):
        text = (self.root / self.IOS).read_text(encoding="utf-8")
        self.assertEqual(self.propose()["proposal"], 7)
        self.main[self.IOS] = text
        self.assertEqual(self.propose()["proposal"], 7)
        self.sent.clear()
        self.main[self.IOS] = text.replace("order: [hostname,", "order: [hostname, clock,")
        with self.assertRaisesRegex(
            Refused, "ios.yml was changed in network/settings.*not in force yet"
        ):
            self.propose()
        self.main = {self.IOS: text, "standards/configlets/ios/domain.j2": "ip domain-name x\n"}
        with self.assertRaisesRegex(Refused, "domain.j2 was changed in network/settings"):
            self.propose()
        self.assertEqual(self.sent, {})

    def test_the_first_one_of_a_platform(self):
        self.assertFalse(self.propose()["first"])
        self.assertTrue(self.propose(platform="nxos")["first"])
        self.assertEqual(
            {file["path"]: file["operation"] for file in self.sent["/contents"]["files"]},
            {
                "standards/platforms/nxos.yml": "create",
                "standards/configlets/nxos/domain.j2": "create",
            },
        )


class ValuesOfOneSwitch(Copy):
    def said(self, branch="", name="one"):
        args = argparse.Namespace(
            cmd="template-check", branch=branch, values_of=name, library=ROOT / "catalog"
        )
        with (
            contextlib.chdir(self.root),
            patch.object(observed, "read", side_effect=AssertionError("it needs no backup")),
            patch.object(command, "emit") as emit,
        ):
            self.assertEqual(command.run(args, [switch("one"), switch("two", "pier")], None), 0)
        return emit.call_args.args[0]

    def test_each_with_the_file_it_comes_from(self):
        self.write("standards/contexts/model-cisco-c9300-48p.yml", "ntp: {servers: [192.0.2.99]}\n")
        found = self.said()
        self.assertEqual((found["switch"], found["note"]), ("one", ""))
        self.assertIn(
            "ntp.servers: [192.0.2.99] (standards/contexts/model-cisco-c9300-48p.yml line 1, instead of "
            "[192.0.2.10, 192.0.2.11] in standards/contexts/global.yml line 13)",
            found["values"],
        )

    def test_with_a_change_that_is_not_merged(self):
        self.write("standards/contexts/role-access.yml", "ntp: {servers: [192.0.2.98]}\n")

        def unpack(folder, target):
            copytree(self.root / folder, Path(target, folder))
            Path(target, folder, "contexts/site-pier.yml").write_text("snmp: {location: Pier}\n")

        with patch("netops.branches.fetch") as fetch, patch("netops.branches.unpack", unpack):
            found = self.said("settings/pier", "two")
        fetch.assert_called_once_with("settings/pier")
        self.assertIn("snmp.location: Pier (standards/contexts/site-pier.yml line 1)", found["values"])
        self.assertIn("whether a role is below another one", found["note"])

    def test_refusals_say_why(self):
        with self.assertRaisesRegex(Refused, "three is not in the device list"):
            self.said(name="three")
        self.write("standards/contexts/site-hq.yml", "npt: {servers: []}\n")
        with self.assertRaisesRegex(Refused, "site-hq.yml, line 1, npt: .*did you mean ntp"):
            self.said()


class NetBox:
    """As much of NetBox's API as tools/standards.py uses: rows, two on a page, and what comes from a file."""

    CONTENT = {
        "extras/config-templates": ("template_code", str),
        "extras/config-context-profiles": ("schema", yaml.safe_load),
        "extras/config-contexts": ("data", yaml.safe_load),
    }
    UNSAID = {"extras/config-contexts": dict.fromkeys((*standards.ASSIGN, *standards.UNASSIGNED), [])}

    def __init__(self, root):
        self.root, self.rows, self.numbers = root, defaultdict(list), count(1)
        self.source = self.add("core/data-sources", name="Standards")["id"]
        self.read()

    def add(self, path, **values):
        self.rows[path].append({"id": next(self.numbers)} | values)
        return self.rows[path][-1]

    def named(self, path, name):
        (row,) = [row for row in self.rows[path] if row.get("name", row.get("path")) == name]
        return row

    def context(self, name):
        return self.named("extras/config-contexts", name)

    def read(self):
        """The data source reads the files, as after a merge. What was made of them before does not follow here."""
        known = {row["path"]: row for row in self.rows["core/data-files"]}
        self.rows["core/data-files"] = []
        for file in sorted((self.root / "standards").rglob("*.*")):
            path, text = file.relative_to(self.root).as_posix(), file.read_bytes()
            row = known.pop(path, None) or {"id": next(self.numbers), "path": path}
            row |= {"hash": sha256(text).hexdigest(), "text": text.decode()}
            self.rows["core/data-files"].append(row)
        for row in self.rows["extras/config-contexts"]:
            if row["data_file"] in {gone["id"] for gone in known.values()}:
                row["data_file"] = None

    def __call__(self, method, path, body=None):
        path, _, query = path.partition("?")
        path = path.rstrip("/")
        if method == "GET":
            return self.page(self.rows[path], parse_qs(query))
        if method == "POST":
            row = self.add(path, **self.UNSAID.get(path, {}))
        else:
            path, _, number = path.rpartition("/")
            (row,) = [row for row in self.rows[path] if row["id"] == int(number)]
        row |= body
        if isinstance(row.get("profile"), dict):
            row["profile"] = self.named("extras/config-context-profiles", row["profile"]["name"])["id"]
        if body.get("data_file"):
            (file,) = [file for file in self.rows["core/data-files"] if file["id"] == body["data_file"]]
            field, made = self.CONTENT[path]
            row[field] = made(file["text"])
        return row

    def page(self, rows, query):
        start = int(query.pop("offset")[0])
        query.pop("limit"), query.pop("fields", None), query.pop("source_id", None)
        for key, wanted in query.items():
            if key == "local_context_data":
                rows = [row for row in rows if row["local_context_data"] is not None]
            elif key == "config_template_id":
                rows = [
                    r
                    for r in rows
                    if r["config_template"] and str(r["config_template"]["id"]) in wanted
                ]
            else:
                rows = [row for row in rows if row[key] in wanted]
        return {"results": rows[start : start + 2], "next": "more" if rows[start + 2 :] else None}


class InNetBox(Copy):
    def setUp(self):
        super().setUp()
        self.write("standards/contexts/site-hq.yml", "ntp: {servers: [192.0.2.99]}\n")
        self.write("standards/contexts/role-core.yml", "snmp: {location: Core room}\n")
        self.write("standards/contexts/model-cisco-c9300-48p.yml", "snmp: {contact: hardware-team}\n")
        self.netbox = NetBox(self.root)
        for path, slugs in (
            ("dcim/platforms", ("eos", "ios")),
            ("dcim/sites", ("hq", "lab", "lab-branch", "lab-cisco")),
            ("dcim/device-roles", ("access", "core")),
            ("dcim/device-types", ("cisco-c9300-48p",)),
        ):
            for slug in slugs:
                self.netbox.add(path, slug=slug, name=slug.upper(), config_template=None)

    def plan(self):
        return standards.plan(standards.load(self.root), self.netbox)

    def settle(self):
        """The plan's notes, once it has been carried out until nothing is left to change."""
        for _ in range(3):
            calls, notes = self.plan()
            if not calls:
                return notes
            for call in calls:
                self.netbox(*call)
        self.fail(f"it wants to change something again and again: {calls}")

    def test_netbox_gets_the_files_and_then_there_is_nothing_to_do(self):
        self.assertEqual(self.settle(), [])
        files = {row["id"]: row["path"] for row in self.netbox.rows["core/data-files"]}
        slugs = {
            row["id"]: row["slug"]
            for path in standards.ASSIGN.values()
            for row in self.netbox.rows[path]
        }
        profile = self.netbox.named("extras/config-context-profiles", "Configuration standard")
        self.assertEqual(profile["schema"]["$id"].rpartition(":")[0], "urn:netops:standard")
        found = {
            row["name"]: (
                files[row["data_file"]],
                row["weight"],
                [slugs[number] for kind in standards.ASSIGN for number in row.get(kind, [])],
            )
            for row in self.netbox.rows["extras/config-contexts"]
            if row["is_active"] and row["profile"] == profile["id"]
        }
        self.assertEqual(found["Standard - global"], ("standards/contexts/global.yml", 1000, []))
        self.assertEqual(
            found["Standard - platform ios"], ("standards/platforms/ios.yml", 2000, ["ios"])
        )
        self.assertEqual(
            found["Standard - model cisco-c9300-48p"],
            ("standards/contexts/model-cisco-c9300-48p.yml", 2500, ["cisco-c9300-48p"]),
        )
        self.assertEqual(found["Standard - site hq"], ("standards/contexts/site-hq.yml", 3000, ["hq"]))
        self.assertEqual(
            found["Standard - role core"], ("standards/contexts/role-core.yml", 3500, ["core"])
        )
        self.assertEqual(len(found), 9)

    def test_a_push_takes_the_template_this_makes(self):
        self.assertEqual(standards.TEMPLATE[0], sections.TEMPLATE)

    def test_a_site_netbox_does_not_have_yet_waits(self):
        self.netbox.rows["dcim/sites"] = self.netbox.rows["dcim/sites"][1:]
        self.assertEqual(
            self.settle(),
            [
                "Standard - site hq: not in NetBox, so standards/contexts/site-hq.yml counts for no switch"
            ],
        )
        names = {row["name"] for row in self.netbox.rows["extras/config-contexts"]}
        self.assertNotIn("Standard - site hq", names)
        self.assertIn("Standard - site lab", names)

    def test_the_standard_is_in_force_before_the_first_switch_is_imported(self):
        """The setup applies it to an empty NetBox, and nothing applies it again when the import finds switches."""
        for path in standards.ASSIGN.values():
            self.netbox.rows[path] = []
        self.assertTrue(all("counts for no switch" in note for note in self.settle()))
        template = self.netbox.named("extras/config-templates", "Configuration standard")["id"]
        ids = {}
        for row in self.netbox.rows["dcim/platforms"]:
            ids[row["slug"]] = row["id"]
            self.assertEqual((row["name"], row["config_template"]), (row["slug"], template))
            context = self.netbox.context(f"Standard - platform {row['slug']}")
            self.assertEqual((context["platforms"], context["is_active"]), ([row["id"]], True))
        self.assertEqual(sorted(ids), ["eos", "ios"])
        settings = self.netbox.rows["plugins/config-diff/platform-settings"]
        self.assertEqual(
            {row["platform"]: row["driver"] for row in settings},
            {ids["eos"]: "arista_eos", ids["ios"]: "cisco_iosxe"},
        )
        self.assertEqual(self.netbox.rows["dcim/sites"], [], "sites belong to the import")

    def test_the_values_of_the_examples_are_named(self):
        (said,) = standards.examples(standards.load(self.root))
        self.assertIn(
            "aaa.tacacs, dns.servers, logging.hosts, ntp.servers, snmp.allowed, snmp.contact, "
            "start.domain, start.server. ",
            said,
        )
        file = self.root / "standards/contexts/global.yml"
        text = file.read_text(encoding="utf-8")
        for example, own in (
            ("192.0.2.", "10.1.1."),
            ("example.internal", "corp.test"),
            ("network-lab", "network-labs"),
        ):
            text = text.replace(example, own)
        file.write_text(text, encoding="utf-8")
        self.assertFalse(standards.examples(standards.load(self.root)))

    def test_what_was_changed_in_netbox_gets_the_reviewed_value_again(self):
        self.settle()
        context = self.netbox.context("Standard - site hq")
        for change, said in (
            (
                {"data": {"ntp": {"servers": ["203.0.113.66"]}}},
                "NetBox has [203.0.113.66], and standards/contexts/",
            ),
            (
                {"data": {"ntp": {"servers": ["192.0.2.99"]}, "dns": {}}},
                "dns: NetBox has {}, and no reviewed file",
            ),
            ({"data": {}, "data_source": None, "data_file": None}, "ntp.servers: NetBox has nothing"),
            ({"data": None}, "ntp.servers: NetBox has nothing"),
            ({"weight": 9000}, None),
            ({"is_active": False}, None),
            ({"profile": None}, None),
            ({"sites": [], "roles": [1]}, None),
            ({"tags": [5]}, None),
        ):
            with self.subTest(change):
                before = dict(context)
                context |= change
                (call,), notes = self.plan()
                self.assertEqual(call[:2], ("PATCH", f"extras/config-contexts/{context['id']}/"))
                self.assertLessEqual(set(call[2]), change.keys() | {"data_file"})
                self.assertEqual(len(notes), 1 if said else 0)
                if said:
                    self.assertTrue(
                        notes[0].startswith("Standard - site hq does not have the values of its file")
                    )
                    self.assertIn(said, notes[0])
                self.assertEqual(self.settle(), [])
                self.assertEqual({key: context[key] for key in before}, before | {"tags": []})
        profile = self.netbox.rows["extras/config-context-profiles"][0]
        profile["schema"] = {}
        self.assertEqual(
            [call[1] for call in self.plan()[0]], [f"extras/config-context-profiles/{profile['id']}/"]
        )
        self.assertEqual(self.settle(), [])

    def test_a_context_no_file_stands_for_is_switched_off(self):
        """Not deleted: whoever made it can look it up. The values of the file must not go on by themselves."""
        self.settle()
        (self.root / "standards/contexts/site-hq.yml").unlink()
        self.netbox.read()
        self.netbox.add(  # made on the page of NetBox, in our name
            "extras/config-contexts",
            **{"name": "Standard - role boss", "weight": 9000, "is_active": True, "profile": None},
            **{"data_source": None, "data_file": None, "data": {"aaa": {"tacacs": []}}},
        )
        calls, notes = self.plan()
        off = {"is_active": False, "profile": None}
        gone = [self.netbox.context(f"Standard - {name}")["id"] for name in ("site hq", "role boss")]
        self.assertEqual(
            calls, [("PATCH", f"extras/config-contexts/{number}/", off) for number in gone]
        )
        self.assertEqual(
            notes,
            [
                f"Standard - {name}: switched off, because no file in standards/ stands for it (any more)"
                for name in ("site hq", "role boss")
            ],
        )
        self.assertEqual(self.settle(), [])
        self.write("standards/contexts/site-hq.yml", "ntp: {servers: [192.0.2.97]}\n")
        self.netbox.read()
        self.settle()
        context = self.netbox.context("Standard - site hq")
        self.assertEqual(
            (context["is_active"], context["data"]["ntp"]["servers"]), (True, ["192.0.2.97"])
        )

    def test_a_context_that_would_count_for_everybody_is_switched_off(self):
        """NetBox drops the assignment with the site, and a context without one counts for every switch."""
        self.settle()
        self.netbox.rows["dcim/sites"] = self.netbox.rows["dcim/sites"][1:]
        self.netbox.context("Standard - site hq")["sites"] = []
        (call,), notes = self.plan()
        self.assertEqual(call[2], {"is_active": False, "profile": None})
        self.assertIn("assigned to nothing it would count for every switch", " ".join(notes))
        self.assertEqual(len(self.settle()), 1, "it is still said that the file counts for no switch")

    def test_a_file_netbox_has_not_read_yet_waits(self):
        self.settle()
        self.write("standards/contexts/site-hq.yml", "ntp: {servers: [192.0.2.97]}\n")
        wait = "NetBox has not read this version of standards/contexts/site-hq.yml yet. It does after every merge: plan again then"
        self.assertEqual(self.plan(), ([], [wait]))
        self.netbox.read()
        self.settle()
        self.assertEqual(
            self.netbox.context("Standard - site hq")["data"], {"ntp": {"servers": ["192.0.2.97"]}}
        )

    def test_a_netbox_that_has_no_schema_yet(self):
        """As in an upgrade: NetBox still reads the version from before."""
        self.netbox.rows["core/data-files"] = [
            row for row in self.netbox.rows["core/data-files"] if row["path"] != "standards/schema.yml"
        ]
        notes = self.settle()
        self.assertEqual(len(notes), 1)
        self.assertIn("NetBox has not read this version of standards/schema.yml yet", notes[0])
        self.assertEqual(self.netbox.rows["extras/config-context-profiles"], [])
        self.netbox.read()
        self.assertEqual(self.settle(), [])
        self.assertTrue(all(row["profile"] for row in self.netbox.rows["extras/config-contexts"]))

    def test_what_else_has_a_say_in_the_values_is_named_and_left_alone(self):
        self.settle()
        theirs = {"is_active": True, "profile": None, "data_source": None, "data_file": None}
        add = partial(self.netbox.add, "extras/config-contexts")
        add(
            name="Firewall team",
            weight=5000,
            data={"ntp": {"servers": []}, "aaa": {}, "zone": 1},
            **theirs,
        )
        add(name="Monitoring", weight=5000, data={"poll": 60}, **theirs)
        add(name="Old", weight=5000, data={"ntp": {}}, **theirs | {"is_active": False})
        other = self.netbox.add("extras/config-templates", name="Theirs")
        device = partial(self.netbox.add, "dcim/devices", platform="ios")
        device(
            name="sw-1", local_context_data={"dns": {"servers": []}, "rack": 3}, config_template=None
        )
        device(name="sw-2", local_context_data={"rack": 3}, config_template=other)
        self.netbox.add(
            "dcim/devices",
            name="fw-1",
            platform="panos",
            local_context_data={"dns": {}},
            config_template=other,
        )
        self.netbox.named("dcim/device-roles", "CORE")["config_template"] = other
        self.netbox.named("dcim/platforms", "EOS")["config_template"] = other
        before = copy_of(self.netbox.rows)
        calls, notes = self.plan()
        self.assertEqual((calls, copy_of(self.netbox.rows)), ([], before))
        self.assertEqual(
            notes,
            [
                "the platform EOS has a config template of its own in NetBox, Theirs, instead of the standard",
                "the config context Firewall team (weight 5000) is not from standards/ and sets aaa, ntp",
                "sw-1 has config context data of its own in NetBox, which counts more than standards/ and sets dns",
                "sw-2 has a config template of its own in NetBox, Theirs, instead of the standard",
                "the role CORE has a config template of its own in NetBox, Theirs, instead of the standard",
            ],
        )

    def run_main(self, *args, calls=(), notes=(), examples=()):
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            patch.dict(os.environ, NETBOX_INTERNAL="http://netbox"),
            patch.object(standards, "plan", return_value=(list(calls), list(notes))),
            patch.object(standards, "examples", return_value=list(examples)),
        ):
            standards.main(list(args))
        return out.getvalue()

    def test_it_says_that_all_is_well_only_when_it_is(self):
        self.assertEqual(self.run_main("plan"), "NetBox matches standards/.\n")
        self.assertEqual(
            self.run_main("plan", notes=["x sets ntp"]), "note: x sets ntp\nNothing to change.\n"
        )
        self.assertEqual(
            self.run_main("plan", examples=["it is not yours"]),
            "note: it is not yours\nNothing to change.\n",
        )
        self.assertIn("Plan sha256: ", self.run_main("plan", calls=[("PATCH", "a/1/", {"b": 1})]))

    def test_nothing_is_planned_while_a_file_does_not_fit(self):
        self.write("standards/contexts/site-hq.yml", "npt: {servers: []}\ndns: {}\n")
        load = partial(standards.load, self.root)
        with (
            patch.object(standards, "load", load),
            patch.object(standards, "plan", side_effect=AssertionError),
            self.assertRaises(SystemExit) as stopped,
        ):
            standards.main(["plan"])
        first, *rest = str(stopped.exception).splitlines()
        self.assertEqual(first, "refused, NetBox stays as it is:")
        self.assertRegex(rest[0], "^standards/contexts/site-hq.yml, line 1, npt: .*did you mean ntp")

    def test_the_setup_shows_what_the_plan_said(self):
        from tools.setup import install

        plan = "PATCH x\nnote: the site is gone\nPlan sha256: 1\n"
        rounds = [plan + plan + "Applied 1 change(s).\n", "note: x sets ntp\nNothing to change.\n", ""]
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            patch.object(install, "netbox_plan", return_value={}),
            patch.object(install, "stored", return_value="x"),
            patch.object(install, "web", return_value="https://x"),
            patch.object(install, "_people"),
            patch.object(install, "reviewed", side_effect=rounds) as reviewed,
        ):
            install.netbox_objects()
        self.assertEqual(
            [line.strip() for line in out.getvalue().splitlines()], ["the site is gone", "x sets ntp"]
        )
        names = [call.args[0] for call in reviewed.call_args_list]
        self.assertEqual(names, ["standards-objects.sh"] * 2 + ["gitea-objects.sh"])

    def test_the_setup_goes_on_until_nothing_is_planned_and_not_for_ever(self):
        from tools.setup import install

        plan = "POST x\nPlan sha256: 1\n"
        with (
            patch.object(install, "reviewed", return_value=plan) as reviewed,
            patch.object(install, "script", return_value="Nothing to change.\n") as script,
        ):
            self.assertEqual(len(install._settled("standards-objects.sh", "The standard")), 4)
            script.return_value = plan
            with self.assertRaisesRegex(Stopped, "sh automation/standards-objects.sh plan$"):
                install._settled("standards-objects.sh", "The standard")
        self.assertEqual(reviewed.call_count, 6)


def copy_of(rows):
    return {path: [dict(row) for row in found] for path, found in rows.items() if found}


class Starting(unittest.TestCase):
    def before(self, platform, port, **values):
        """What a new switch gets before the lines of the standard (standards/start/)."""
        address = SimpleNamespace(ip="10.0.2.130", netmask="255.255.255.128", prefixlen=25)
        start = {"server": "10.0.2.50", "domain": "corp.test", "user": "admin", "gateway": "10.0.2.129"}
        device = standard.record("sw", platform, "hq", "access", "X")
        device.primary_ip4 = SimpleNamespace(
            address=address, assigned_object=SimpleNamespace(name=port)
        )
        env = SandboxedEnvironment(loader=FileSystemLoader(str(EXAMPLE)))
        env.filters |= sections.FILTERS
        template = env.get_template(f"standards/start/{platform}.j2")
        text = template.render(device=device, **({"start": start, "standard": {"order": []}} | values))
        return [line for line in text.splitlines() if line.strip()]

    def test_its_syslog_goes_where_its_management_is(self):
        self.assertIn("logging host 10.0.2.50", self.before("ios", "Vlan99"))
        lines = self.before("ios", "GigabitEthernet0/0")
        self.assertIn("ip route vrf Mgmt-vrf 0.0.0.0 0.0.0.0 10.0.2.129", lines)
        self.assertIn("logging host 10.0.2.50 vrf Mgmt-vrf", lines)

    def test_the_access_list_is_in_use_unless_it_would_keep_this_platform_out(self):
        bound = "snmp-server ipv4 access-list SNMP-ACL"
        for order, allowed, wanted in (
            (["snmp_acl"], ["10.0.2.50", "10.0.2.51"], True),
            (["snmp_acl"], ["10.0.2.51"], False),
            ([], ["10.0.2.50"], False),  # there is no such list then
        ):
            with self.subTest(order=order, allowed=allowed):
                values = {"standard": {"order": order}, "snmp": {"allowed": allowed}}
                self.assertEqual(bound in self.before("eos", "Management1", **values), wanted)

    def test_every_password_is_filled_in_or_named(self):
        text = "username a secret <secret local-admin>\n key <secret tacacs>\n"
        with self.assertRaisesRegex(Stopped, r"template-password tacacs$"):
            starting.filled(text, {"local-admin": "x"})
        filled = starting.filled(text, {"local-admin": r"a\1", "tacacs": "b", "other": "c"})
        self.assertEqual(filled, "username a secret a\\1\n key b\n")


if __name__ == "__main__":
    unittest.main()
