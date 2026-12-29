"""What the files of the standard say for a device (netops_inventory.contexts). lab/contexts_check.py asks NetBox the same."""

import copy
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from shutil import copytree

from netops_inventory import contexts

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "tests/example"
# (what is tried, the lighter one, the heavier one, what NetBox makes of both). lab/contexts_check.py has NetBox do it.
MERGES = (
    ("names merge", {"a": {"x": 1}}, {"a": {"y": 2}}, {"a": {"x": 1, "y": 2}}),
    ("the heavier value counts", {"a": {"x": 1, "y": 1}}, {"a": {"x": 2}}, {"a": {"x": 2, "y": 1}}),
    ("a list is replaced as a whole", {"a": [1, 2]}, {"a": [3]}, {"a": [3]}),
    ("by an empty one too", {"a": {"x": [1]}}, {"a": {"x": []}}, {"a": {"x": []}}),
    (
        "nothing replaces a value",
        {"a": {"x": [1], "y": 1}},
        {"a": {"x": None}},
        {"a": {"x": None, "y": 1}},
    ),
    ("nothing replaces names", {"a": {"x": 1}}, {"a": None}, {"a": None}),
    ("no names replace names", {"a": {"x": 1}}, {"a": {}}, {"a": {}}),
    ("also further down", {"a": {"b": {"x": 1}, "c": 1}}, {"a": {"b": {}}}, {"a": {"b": {}, "c": 1}}),
    ("a value replaces names", {"a": {"x": {"y": 1}}}, {"a": {"x": "z"}}, {"a": {"x": "z"}}),
    ("names replace a value", {"a": "z"}, {"a": {"x": 1}}, {"a": {"x": 1}}),
    ("names replace nothing", {"a": None}, {"a": {"x": 1}}, {"a": {"x": 1}}),
    ("names fill no names", {"a": {}}, {"a": {"x": 1}}, {"a": {"x": 1}}),
    ("false and 0 are values", {"a": True, "b": 1}, {"a": False, "b": 0}, {"a": False, "b": 0}),
    ("what only one of them has stays", {"a": 1}, {"b": {}}, {"a": 1, "b": {}}),
    ("names in a list do not merge", {"a": [{"x": 1}]}, {"a": [{"y": 1}]}, {"a": [{"y": 1}]}),
)


def leaves(value, path=()):
    if isinstance(value, dict) and value:
        return {k: v for key, item in value.items() for k, v in leaves(item, (*path, key)).items()}
    return {path: value}


class Merging(unittest.TestCase):
    def test_names_merge_and_everything_else_is_replaced(self):
        for what, lighter, heavier, wanted in MERGES:
            with self.subTest(what):
                before = copy.deepcopy((lighter, heavier))
                values, origins = contexts.combine(
                    [(lighter, lambda path: "lighter"), (heavier, lambda path: "heavier")]
                )
                self.assertEqual(values, wanted)
                self.assertEqual((lighter, heavier), before, "the files' values stay as they are")
                self.assertEqual(
                    {path: origin.value for path, origin in origins.items()}, leaves(wanted)
                )
                for path, origin in origins.items():
                    self.assertEqual(origin.place, "heavier" if path in leaves(heavier) else "lighter")

    def test_every_value_says_where_it_comes_from_and_what_it_replaced(self):
        layers = [
            ({"ntp": {"servers": [1], "zone": "x"}}, lambda path: "global"),
            ({"ntp": {"servers": [2]}}, lambda path: "site"),
            ({"ntp": {"servers": [3]}}, lambda path: "role"),
        ]
        origins = contexts.combine(layers)[1]
        self.assertEqual(
            origins["ntp", "servers"], contexts.Origin([3], "role", (([2], "site"), ([1], "global")))
        )
        self.assertEqual(origins["ntp", "zone"], contexts.Origin("x", "global"))
        gone = contexts.combine([layers[0], ({"ntp": {}}, lambda path: "site")])[1]
        self.assertEqual(
            gone, {("ntp",): contexts.Origin({}, "site", (([1], "global"), ("x", "global")))}
        )

    def test_below_another_role(self):
        rows = [
            {"id": 7, "slug": "access", "parent": None},
            {"id": 9, "slug": "floor", "parent": {"id": 7, "display": "Access"}},
            {"id": 11, "slug": "desk", "parent": {"id": 9, "display": "Floor"}},
        ]
        parents = contexts.parents(rows)
        self.assertEqual(parents, {"access": None, "floor": "access", "desk": "floor"})
        self.assertEqual(contexts.above("desk", parents), ["desk", "floor", "access"])
        self.assertEqual(contexts.above("core", {}), ["core"])
        self.assertEqual(contexts.above(None, parents), [])
        self.assertEqual(contexts.above("a", {"a": "b", "b": "a"}), ["a", "b"])


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        copytree(EXAMPLE / "standards", self.root / "standards")

    def write(self, name, text):
        path = self.root / "standards" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def values(self, site="hq", role="access", **more):
        return contexts.Contexts(self.root).merged("ios", site, role, **more)


class Reading(Folder):
    def problems(self, text, name="contexts/site-hq.yml"):
        self.write(name, text)
        return contexts.check(self.root)

    def test_what_is_read_is_what_is_written_there(self):
        """YAML turns some words into something else without saying so, and a second name replaces the first one."""
        for text, wanted in (
            ("", ": is empty; write a value into it or delete the file"),
            ("# only a remark\n", ": is empty; write a value into it or delete the file"),
            ("{}\n", ": is empty; write a value into it or delete the file"),
            ("- ntp\n", ": has to be names with values, such as ntp: {servers: [10.1.1.10]}"),
            (
                "ntp:\n  servers: []\nntp:\n  servers: []\n",
                ", line 3, ntp: is there twice, first in line 1",
            ),
            (
                "start:\n  user: 010\n",
                ", line 2, start.user: 010 means something else to YAML; put it in quotes",
            ),
            (
                "ntp:\n  servers:\n    - 10.1.1.1\n    - 2026-01-01\n",
                ", line 4, ntp.servers (entry 2): 2026-01-01 means something else to YAML; put it in quotes",
            ),
            (
                "banner: {login: yes}\n",
                ", line 1, banner.login: yes means something else to YAML; put it in quotes",
            ),
            ("on: {login: x}\n", ", line 1: on is no name; put it in quotes or write it out"),
            ("ntp: &x {servers: [*x]}\n", ", line 1, ntp.servers (entry 1): contains itself"),
            ("ntp: {servers: [10.1.1.1}\n", ", line 1: is not YAML: while parsing a flow sequence"),
            (
                'banner: {login: "\\0"}\n',
                ", line 1, banner.login: has a character that cannot be printed",
            ),
        ):
            with self.subTest(text):
                (said,) = self.problems(text)
                self.assertTrue(said.startswith("standards/contexts/site-hq.yml" + wanted), said)
        for text in (
            "a: 1:30",
            "a: 0x1F",
            "a: 1_000",
            "a: 17.10",
            "a: .inf",
            "a: ~x\nb: =",
        ):
            with self.subTest(text), self.assertRaisesRegex(contexts.Invalid, "put it in quotes"):
                self.write("try.yml", text)
                contexts.load(self.root / "standards/try.yml")

    def test_ordinary_values(self):
        text = "a: 1\nb: -7\nc: 1.5\nd: true\ne: False\nf: null\ng: '010'\nh: text with 010\ni: [1e3, {y: 1}]\nj: 2026-01\n"
        self.write("try.yml", text)
        values, lines = contexts.load(self.root / "standards/try.yml")
        wanted = {"a": 1, "b": -7, "c": 1.5, "d": True, "e": False, "f": None, "g": "010"}
        self.assertEqual(
            values, wanted | {"h": "text with 010", "i": ["1e3", {"y": 1}], "j": "2026-01"}
        )
        self.assertEqual((lines["a",], lines["g",], lines["i", 1, "y"]), (1, 7, 9))

    def test_a_file_name_nothing_would_read_is_refused(self):
        for name in (
            "pier.yml",
            "site-.yml",
            "site-hq.yaml",
            "Global.yml",
            "region-x.yml",
            "site-a b.yml",
        ):
            with self.subTest(name):
                (said,) = self.problems("ntp: {servers: []}\n", f"contexts/{name}")
                self.assertEqual(
                    said,
                    f"standards/contexts/{name}: name it global.yml or one of model-MODEL.yml, site-SITE.yml, "
                    "role-ROLE.yml",
                )
                (self.root / "standards/contexts" / name).unlink()
        (said,) = self.problems("standard: {}\n", "platforms/nxos.yaml")
        self.assertEqual(
            said, "standards/platforms/nxos.yaml: name it PLATFORM.yml, for example ios.yml"
        )

    def test_a_value_that_does_not_fit_is_named_with_what_is_expected(self):
        text = "has to be text of up to 200 plain letters, digits and signs, without ? (a switch takes no others)"
        for values, wanted in (
            (
                "npt: {servers: []}",
                "npt: is no value of this standard, and no template uses it; did you mean ntp?",
            ),
            ("ntp: {server: []}", "ntp.server: is not known; did you mean servers?"),
            ("ntp: {zone: x}", "ntp.zone: is not known; there is servers"),
            (
                "ntp: {servers: 10.1.1.10}",
                "ntp.servers: has to be a list of addresses or host names, such as [10.1.1.10, 10.1.1.11], not 10.1.1.10",
            ),
            (
                "ntp: {servers: [ntp.example.org, 192.0.2.300]}",
                "ntp.servers (entry 2): has to be an address or a host name, such as 10.1.1.10, or with the VRF it is "
                "reached in {address: 10.1.1.10, vrf: Mgmt-vrf}, not 192.0.2.300",
            ),
            ("ntp: {servers: [10.1.1.1, 10.1.1.1]}", "ntp.servers: has an entry twice"),
            (
                "ntp: {servers: }",
                "ntp.servers: has no value; it has to be a list of addresses or host names, such as [10.1.1.10, 10.1.1.11]",
            ),
            ("ntp:", "ntp: has no value; it has to be names with values, such as servers"),
            (
                "aaa: {tacacs: [{name: TAC1}]}",
                "aaa.tacacs (entry 1): lacks address; it has to be a server with name and address, such as "
                "{name: TAC1, address: 10.1.1.40}",
            ),
            (
                "snmp: {location: }",
                f"snmp.location: has no value; it {text}",
            ),
            ("snmp: {location: 12}", f"snmp.location: {text}, not 12; put it in quotes"),
            ("snmp: {location: 'Which rack?'}", f"snmp.location: {text}, not Which rack?"),
            (
                "standard: {push: []}",
                "standard: belongs into standards/platforms/PLATFORM.yml; jobs read it only there",
            ),
        ):
            with self.subTest(values):
                self.assertEqual(
                    self.problems(values + "\n"), [f"standards/contexts/site-hq.yml, line 1, {wanted}"]
                )

    def test_everything_that_is_wrong_is_said_at_once(self):
        self.write("contexts/role-core.yml", "dns:\n  servers: [dns.example.org]\n  zone: x\n")
        self.write("contexts/region-x.yaml", "a: 1\n")
        self.assertEqual(
            len(self.problems("npt: {}\n")), 1, "the names come first: they decide what is read"
        )
        (self.root / "standards/contexts/region-x.yaml").unlink()
        self.assertEqual(
            [said.split(": ")[0] for said in contexts.check(self.root)],
            [
                "standards/contexts/site-hq.yml, line 1, npt",
                "standards/contexts/role-core.yml, line 2, dns.servers (entry 1)",
                "standards/contexts/role-core.yml, line 3, dns.zone",
            ],
        )

    def test_a_password_is_refused_and_not_repeated(self):
        for values in (
            "aaa: {tacacs: [{name: A, address: 10.1.1.1, key: Sup3rSecret}]}",
            "snmp: {contact: '$9$abcdefgh$Sup3rSecret'}",
            "banner: {login: 'key 7 0822455D0A16'}",
            "snmp: {location: 0123456789abcdef0123456789abcdef}",
        ):
            with self.subTest(values):
                (said,) = self.problems(values + "\n")
                self.assertIn("looks like a password", said)
                self.assertNotRegex(said, "Sup3r|0822455D0A16|0123456789")
        self.assertEqual(self.problems("aaa: {tacacs: [{name: A, address: 10.1.1.1, key: dmz}]}\n"), [])

    def test_what_a_block_is_made_of_has_to_be_there(self):
        needs = (
            "the block ntp needs ntp.servers, and no file has it; if there is none, write so: an empty list, or '' for "
            "a text"
        )
        self.assertEqual(self.problems("ntp: {}\n"), [f"standards/contexts/site-hq.yml: {needs}"])
        self.assertEqual(self.problems("ntp: {servers: []}\n"), [], "no servers, and it says so")
        path = self.root / "standards/contexts/global.yml"
        text = path.read_text(encoding="utf-8")
        path.write_text(
            text.replace("ntp:\n  servers: [192.0.2.10, 192.0.2.11]\n", ""), encoding="utf-8"
        )
        self.assertEqual(
            contexts.check(self.root),
            [f"standards/platforms/{platform}.yml: {needs}" for platform in ("eos", "ios")],
        )

    def test_a_block_that_nothing_says_the_lines_of(self):
        path = self.root / "standards/platforms/ios.yml"
        text = path.read_text(encoding="utf-8")
        for old, new, wanted in (
            (
                "order: [hostname,",
                "order: [hostname, vty,",
                ": standard.order has vty, but standard.blocks does not say which lines it owns",
            ),
            (
                "push: [vlans,",
                "push: [vty, vlans,",
                ": standard.push has vty, which is not in standard.order",
            ),
            (
                "ntp: {owns:",
                "ntp: {own:",
                ", line 22, standard.blocks.ntp.own: is not known; did you mean owns?",
            ),
            (
                "owns: '^ntp server '",
                "owns: '^ntp (server '",
                ", line 22, standard.blocks.ntp.owns: has to be a pattern (regular expression) for lines, such as "
                "'^ntp server ', not ^ntp (server ",
            ),
        ):
            with self.subTest(new):
                self.assertEqual(text.count(old), 1)
                said = self.problems(text.replace(old, new), "platforms/ios.yml")
                self.assertEqual(said, ["standards/platforms/ios.yml" + wanted])

    def test_a_template_of_your_own_brings_values_of_its_own(self):
        self.assertIn("no template uses it", self.problems("vty: {acl: ADMINS}\n")[0])
        self.write("configlets/ios/vty.j2", "line vty 0 4\n access-class {{ vty.acl }} in\n")
        self.assertEqual(contexts.check(self.root), [])
        self.assertEqual(self.values().values["vty"], {"acl": "ADMINS"})

    def test_the_command_says_what_is_wrong(self):
        def run():
            return subprocess.run(
                [sys.executable, "-m", "netops_inventory.contexts", str(self.root)],
                env=os.environ | {"PYTHONPATH": str(ROOT / "packages/inventory")},
                capture_output=True,
                text=True,
            )

        self.assertEqual(
            (run().returncode, run().stdout), (0, "The files in standards/ fit together.\n")
        )
        self.write("contexts/site-hq.yml", "npt: {}\n")
        self.assertEqual(run().returncode, 1)
        self.assertIn("site-hq.yml, line 1, npt", run().stderr)


class ForOneDevice(Folder):
    def setUp(self):
        super().setUp()
        for name in ("model-cisco-c9300-48p", "site-hq", "role-access", "role-floor", "role-aaa"):
            self.write(f"contexts/{name}.yml", f"ntp: {{servers: [{name}.example.org]}}\n")

    def server(self, **device):
        (server,) = (
            contexts.Contexts(self.root)
            .merged(**{"platform": "ios", "site": "pier"} | device)
            .values["ntp"]["servers"]
        )
        return server.partition(".")[0]

    def test_the_more_specific_file_counts(self):
        model = "cisco-c9300-48p"
        self.assertEqual(self.server(model=model), "model-cisco-c9300-48p")
        self.assertEqual(self.server(model="cisco-c9300-48p-a", site="hq"), "site-hq")
        self.assertEqual(self.server(model=model, site="hq"), "site-hq")
        self.assertEqual(self.server(model=model, site="hq", role="access"), "role-access")
        everybody = self.values(site="pier", role="core").values["ntp"]["servers"]
        self.assertEqual(everybody, ["192.0.2.10", "192.0.2.11"])

    def test_the_file_of_a_role_counts_for_the_roles_below_it(self):
        parents = {"roles": {"desk": "access", "floor": "access", "aaa": "access"}, "platforms": {}}
        self.assertEqual(self.server(role="desk", parents=parents), "role-access")
        # Both have the same weight in NetBox: then the later name counts, whichever of them is the narrower one.
        self.assertEqual(self.server(role="floor", parents=parents), "role-floor")
        self.assertEqual(self.server(role="aaa", parents=parents), "role-access")
        files = contexts.Contexts(self.root)
        self.assertEqual(files.merged("ios", "pier", "desk", parents=parents).note, "")
        alone = files.merged("ios", "pier", "desk")
        self.assertEqual(alone.values["ntp"]["servers"], ["192.0.2.10", "192.0.2.11"])
        self.assertIn("whether a role is below another one", alone.note)

    def test_the_file_of_a_platform_counts_for_the_platforms_below_it(self):
        files = contexts.Contexts(self.root)
        below = files.merged("ios-xe", "pier", parents={"roles": {}, "platforms": {"ios-xe": "ios"}})
        self.assertEqual(below.values["standard"], files.merged("ios", "pier").values["standard"])
        self.assertNotIn("standard", files.merged("ios-xe", "pier").values)

    def test_each_value_with_the_line_it_comes_from(self):
        self.write(
            "contexts/site-hq.yml",
            "# Our clock\nntp:\n  servers:\n    - 10.1.1.1\nsnmp: {location: Hall 3}\n",
        )
        said = contexts.explain(self.values(role="core"))
        self.assertIn(
            "ntp.servers: [10.1.1.1] (standards/contexts/site-hq.yml line 3, instead of [192.0.2.10, 192.0.2.11] in "
            "standards/contexts/global.yml line 13)",
            said,
        )
        self.assertIn("snmp.location: Hall 3 (standards/contexts/site-hq.yml line 5)", said)
        self.assertIn("standard: which lines belong to which block (standards/platforms/ios.yml)", said)
        self.assertFalse([line for line in said if line.startswith("standard.")])


class ComparedWithNetBox(Folder):
    def setUp(self):
        super().setUp()
        self.write("contexts/site-hq.yml", "snmp:\n  location: Hall 3\n")
        self.reviewed = self.values()
        self.live = copy.deepcopy(self.reviewed.values)

    def said(self):
        return contexts.unreviewed(self.live, self.reviewed)

    def test_the_same_values_say_nothing(self):
        self.assertEqual(self.said(), [])
        self.live |= {"monitoring": {"ntp": ["10.9.9.9"]}, "rack": None}  # other people's contexts
        self.assertEqual(self.said(), [])

    def test_what_somebody_changed_in_netbox_is_named(self):
        self.live["ntp"]["servers"] = ["10.9.9.9"]
        del self.live["snmp"]["location"]
        self.live["dns"]["servers"] += ["10.9.9.8"]
        self.live["start"]["gateway"] = "10.9.9.1"
        self.live["standard"]["push"] = ["vlans"]
        self.assertEqual(
            self.said(),
            [
                "dns.servers: NetBox has [192.0.2.20, 192.0.2.21, 10.9.9.8], and standards/contexts/global.yml line 11 "
                "has [192.0.2.20, 192.0.2.21]",
                "ntp.servers: NetBox has [10.9.9.9], and standards/contexts/global.yml line 13 has "
                "[192.0.2.10, 192.0.2.11]",
                "snmp.location: NetBox has nothing, and standards/contexts/site-hq.yml line 2 has Hall 3",
                "standard.push: NetBox has [vlans], and standards/platforms/ios.yml line 5 has [vlans, interfaces]",
                "start.gateway: NetBox has 10.9.9.1, and no reviewed file has it",
            ],
        )

    def test_no_value_and_another_kind_of_value_are_differences_too(self):
        for value in ({}, None, [], "192.0.2.10", ["192.0.2.11", "192.0.2.10"], {"0": "192.0.2.10"}):
            with self.subTest(value):
                self.live["ntp"]["servers"] = value
                self.assertTrue(self.said()[0].startswith("ntp.servers"), self.said())
        self.live["ntp"] = {}
        self.assertEqual(
            self.said(),
            [
                "ntp: NetBox has {}, and no reviewed file has it",
                "ntp.servers: NetBox has nothing, and standards/contexts/global.yml line 13 has "
                "[192.0.2.10, 192.0.2.11]",
            ],
        )

    def test_a_value_of_a_template_of_your_own_counts_too(self):
        self.write("configlets/ios/vty.j2", "line vty 0 4\n access-class {{ vty.acl }} in\n")
        self.reviewed = self.values()
        self.live["vty"] = {"acl": "ANY"}
        self.assertEqual(self.said(), ["vty.acl: NetBox has ANY, and no reviewed file has it"])

    def test_a_password_typed_into_netbox_is_not_repeated(self):
        self.live["aaa"]["tacacs"][0]["key"] = "Sup3rSecret"
        (said,) = self.said()
        self.assertIn(
            "aaa.tacacs: NetBox has [{name: TAC1, address: 192.0.2.40, key: (not shown: ", said
        )
        self.assertNotIn("Sup3r", said)

    def test_without_an_answer_from_netbox(self):
        with self.assertRaisesRegex(ValueError, "no config context"):
            contexts.unreviewed(None, self.reviewed)


if __name__ == "__main__":
    unittest.main()
