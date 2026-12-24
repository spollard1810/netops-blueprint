import random
import tempfile
import unittest
from ipaddress import ip_network
from pathlib import Path

from connectors.solarwinds import connector
from lab.swis import Orion
from netops_inventory import mapping, onboard

ROOT = Path(__file__).resolve().parents[1]
ALLOWED = [ip_network("192.0.2.0/24")]


def node(number, custom=None, **values):
    return {
        "NodeID": number,
        "IPAddress": f"192.0.2.{number}",
        "Caption": f"access-{number:02}",
        "SysName": "",
        "MachineType": "Catalyst 9300-24T",
        "custom": custom or {},
        **values,
    }


class Case(unittest.TestCase):
    def fields(self, local=None):
        with tempfile.TemporaryDirectory() as folder:
            if local:
                Path(folder, "solarwinds.yml").write_text(local, encoding="utf-8")
            return connector.load_mapping(folder)

    def run_import(self, *nodes, local=None):
        orion = Orion()
        orion.nodes = list(nodes)
        self.queries = []

        def query(sql, **params):
            self.queries.append(sql)
            return orion.query(sql, params)

        fields = self.fields(local)
        rows, self.absent = connector.collect(query, fields)
        return onboard.place(connector.records(rows, fields), ALLOWED)


class Placement(Case):
    def test_region_site_and_nested_locations(self):
        custom = {
            "Region": "West",
            "Site": "Harbor",
            "Building": "Building 2",
            "Floor": "3",
            "Room": "IDF 3A",
        }
        result = self.run_import(node(1, custom))
        self.assertEqual(
            result["sites"],
            [
                {
                    "slug": "harbor",
                    "name": "Harbor",
                    "region": {"slug": "west", "name": "West"},
                    "locations": [
                        {"path": ["building-2"], "name": "Building 2"},
                        {"path": ["building-2", "3"], "name": "3"},
                        {"path": ["building-2", "3", "idf-3a"], "name": "IDF 3A"},
                    ],
                }
            ],
        )
        device = result["devices"][0]
        self.assertEqual(
            (device["platform"], device["role"], device["blocking"]), ("ios", "access", [])
        )

    def test_spelling_does_not_split_a_site_or_depend_on_order(self):
        rows = [
            node(i, {"Site": s}) for i, s in enumerate(["Harbor", "HARBOR", "harbor ", "Harbor"], 1)
        ]
        for seed in range(5):
            addresses = [r["NodeID"] for r in rows]
            random.Random(seed).shuffle(addresses)
            shuffled = [node(i, r["custom"]) for i, r in zip(sorted(addresses), rows, strict=True)]
            self.assertEqual([s["name"] for s in self.run_import(*shuffled)["sites"]], ["Harbor"])

    def test_no_site_is_noted_but_not_blocked(self):
        device = self.run_import(node(1, {"Building": "B2"}))["devices"][0]
        self.assertEqual((device["site"], device["location"], device["blocking"]), ("unplaced", [], []))
        self.assertEqual(device["notes"], ["source gives no site"])

    def test_devices_that_must_never_be_contacted(self):
        result = self.run_import(
            node(1, IPAddress="198.51.100.1"),
            node(2, IPAddress=None),
            node(3, MachineType="Windows 2022 Server"),
            node(4, Caption="twin"),
            node(5, Caption="TWIN"),
            node(6, IPAddress="192.0.2.7"),
            node(7),
            node(8),
        )
        blocked = {d["id"]: d["blocking"] for d in result["devices"]}
        self.assertEqual(blocked["1"], ["address outside management_networks"])
        self.assertEqual(blocked["2"], ["no usable management address"])
        self.assertEqual(blocked["3"], ["unsupported model: Windows 2022 Server"])
        self.assertEqual(blocked["4"], ["name used by several devices"])
        self.assertEqual(blocked["5"], blocked["4"])
        self.assertEqual(blocked["6"], ["address used by several devices"])
        self.assertEqual(blocked["7"], blocked["6"])
        self.assertEqual(blocked["8"], [])

    def test_site_in_two_regions_gets_none(self):
        result = self.run_import(
            node(1, {"Site": "Harbor", "Region": "West"}), node(2, {"Site": "Harbor", "Region": "East"})
        )
        self.assertIsNone(result["sites"][0]["region"])

    def test_networks_file_refuses_everything(self):
        self.assertEqual(onboard.networks(ROOT / "examples/onboarding.yml"), ALLOWED)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "onboarding.yml")
            for text in (
                "management_networks: [0.0.0.0/0]",
                "management_networks: []",
                "networks: [192.0.2.0/24]",
            ):
                path.write_text(text, encoding="utf-8")
                with self.subTest(text), self.assertRaises(ValueError):
                    onboard.networks(path)


class CompanyMapping(Case):
    LOCAL = """
fields:
  site: [custom.Town, {from: Location, pattern: '^(?P<value>[^/]+)/'}]
  room: {from: Location, pattern: '/\\s*(?P<value>[^/]+)$'}
values:
  site: {HQ: Headquarters}
"""

    def test_local_file_changes_only_what_it_names(self):
        result = self.run_import(
            node(1, {"Town": "hq"}),
            node(2, Location="Harbor / Floor 3 / IDF 3A", SysName="SW-2.example.net"),
            local=self.LOCAL,
        )
        first, second = result["devices"]
        self.assertEqual(
            ([s["name"] for s in result["sites"]], first["site"]),
            (["Harbor", "Headquarters"], "headquarters"),
        )
        self.assertEqual(
            (second["name"], second["site"], second["location"]), ("sw-2", "harbor", ["idf-3a"])
        )
        self.assertEqual(second["platform"], "ios")

    def test_absent_custom_properties_are_reported_not_queried(self):
        self.run_import(node(1, {"City": "Harbor"}))
        self.assertIn("custom.Site", self.absent)
        self.assertNotIn("custom.City", self.absent)
        self.assertNotIn("CustomProperties.Site", " ".join(self.queries))
        self.assertIn("N.CustomProperties.City AS ", " ".join(self.queries))

    def test_a_site_can_be_a_solarwinds_group(self):
        result = self.run_import(
            node(1, groups=["Site - Harbor", "Core"]),
            node(2, groups=["Core"]),
            node(3),
            local="fields: {site: {from: group, pattern: 'Site - (?P<value>[^;]+)'}}",
        )
        self.assertEqual([d["site"] for d in result["devices"]], ["harbor", "unplaced", "unplaced"])
        self.assertNotIn("N.group", " ".join(self.queries))
        self.run_import(node(1))
        self.assertNotIn("ContainerMembers", " ".join(self.queries), "asked only when mapped")

    def test_wrong_files_are_refused_with_a_reason(self):
        for text, reason in (
            ("fields: {sight: custom.Site}", "unknown name sight; use: .*site"),
            ("fields: {site: {from: Location, pattern: '(.*)'}}", "value"),
            ("fields: {site: 'City FROM Orion.Nodes--'}", "invalid field name"),
            ("fields: {address: }", "map these fields: address"),
            ("password: x", "expected only fields and values"),
        ):
            with self.subTest(text), self.assertRaisesRegex(ValueError, reason):
                self.fields(text)

    def test_secrets_are_never_read(self):
        for name in ("Community", "RWCommunity", "SNMPv3Credentials.Username"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "never read"):
                self.run_import(node(1), local=f"fields: {{room: {name}}}")
        self.assertFalse([sql for sql in self.queries if "TOP 500" in sql])


class Rules(unittest.TestCase):
    def test_fallback_match_default_and_nested(self):
        fields = mapping.Mapping(
            "demo",
            {
                "a": ["x", "deep.y"],
                "b": {"from": "x", "match": {"^cam": "camera"}, "default": "other"},
                "c": {"default": "fixed"},
            },
        )
        self.assertEqual(fields.get("a", {"x": " ", "deep": {"y": 0}}), "0")
        self.assertEqual(
            [fields.get("b", {"x": v}) for v in ("CAM-1", "pc", None)], ["camera", "other", "other"]
        )
        self.assertEqual((fields.get("c", {}), fields.get("a", {})), ("fixed", None))
        self.assertEqual(fields.sources(), ["deep.y", "x"])


if __name__ == "__main__":
    unittest.main()
