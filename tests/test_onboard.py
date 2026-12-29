import random
import tempfile
import unittest
from ipaddress import ip_network
from pathlib import Path
from unittest.mock import Mock, patch

from connectors.solarwinds import connector
from lab.swis import Orion
from netops.netbox import every
from netops.onboarding import Import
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


class Netbox:
    """NetBox as far as an import asks it: remembers what is written and refuses the objects named."""

    def __init__(self, refuse=()):
        self.refuse, self.writes = set(refuse), []

    def one(self, path, **query):
        return None

    def write(self, method, path, body):
        if body.get("slug") in self.refuse:
            raise RuntimeError(f"NetBox {method} {path}: refused")
        self.writes.append((method, path, body))
        return {**body, "id": 100 + len(self.writes)}

    def management(self, found, address, interface):
        pass


def record(number, **values):
    return {
        "id": str(number),
        "name": f"sw-{number}",
        "address": f"192.0.2.{number}",
        "model": "unlisted",
        "platform": "ios",
        "role": "access",
        "site": "harbor",
        "location": [],
        "blocking": [],
        **values,
    }


def stored(number, **values):
    """The device of record(number) as NetBox holds it after an import."""
    return {
        "id": number,
        "name": f"sw-{number}",
        "status": {"value": "active"},
        "site": {"id": 1, "slug": "harbor"},
        "location": None,
        "platform": {"slug": "ios"},
        "primary_ip4": {"address": f"192.0.2.{number}/32"},
        "custom_fields": {"orion_key": f"solarwinds:{number}"},
        **values,
    }


def sites(*names):
    return [{"slug": name, "name": name, "region": None, "locations": []} for name in names]


def importer(nb, rows, source="solarwinds", **options):
    harbor = [{"id": 1, "slug": "harbor"}]
    with patch("netops.onboarding.every", side_effect=[[], harbor, [], rows]):
        return Import(nb, source, ROOT / "tests", **options)


class Ownership(unittest.TestCase):
    def test_a_device_another_source_writes_is_neither_linked_nor_changed(self):
        cloud = stored(1, custom_fields={"meraki_serial": "Q2XX"}, primary_ip4=None)
        both = stored(2, custom_fields={"orion_key": "solarwinds:2", "ion_element": "77"})
        nb = Netbox()
        report = importer(nb, [cloud, both]).run(
            {"devices": [record(1), record(2, name="renamed")], "sites": sites("harbor")}
        )
        reasons = {row["id"]: row["reasons"][0] for row in report["held_back"]}
        self.assertIn("meraki (meraki_serial: Q2XX)", reasons["1"])
        self.assertIn("ion (ion_element: 77)", reasons["2"])
        self.assertEqual((nb.writes, report["linked"], report["renamed"]), ([], [], []))

    def test_a_name_alone_does_not_adopt_a_different_kind_of_device(self):
        nb = Netbox()
        router = record(1, address=None, platform="ion", role="router")
        run = importer(nb, [stored(1, custom_fields={})], "ion", key="ion_element")
        report = run.run({"devices": [router], "sites": sites("harbor")})
        self.assertIn("has platform ios", report["held_back"][0]["reasons"][0])
        self.assertEqual(nb.writes, [])


class Isolation(unittest.TestCase):
    def test_a_site_netbox_refuses_holds_back_only_its_own_devices(self):
        nb = Netbox(refuse=["pier"])
        devices = [record(1, site="pier"), record(2)]
        report = importer(nb, []).run({"devices": devices, "sites": sites("harbor", "pier")})
        self.assertEqual([row["id"] for row in report["held_back"]], ["1"])
        self.assertIn("site pier could not be created", report["held_back"][0]["reasons"][0])
        self.assertEqual(report["created"]["devices"], 1)


class Plausibility(unittest.TestCase):
    def test_mass_moves_stop_before_any_write_unless_reviewed(self):
        rows = [stored(n) for n in range(1, 21)]
        placed = {
            "devices": [record(n, site="pier" if n <= 2 else "harbor") for n in range(1, 21)],
            "sites": sites("harbor", "pier"),
        }
        nb = Netbox()
        for options in ({}, {"max_moves": 1}):
            with (
                self.subTest(options=options),
                self.assertRaisesRegex(ValueError, r"move 2 devices of 20 .*harbor -> pier \(2\)"),
            ):
                importer(nb, rows, **options).run(placed)
        self.assertEqual(nb.writes, [])
        self.assertEqual(len(importer(nb, rows, max_moves=2).run(placed)["moved"]), 2)

    def test_growth_beyond_the_known_inventory_needs_a_reviewed_scope(self):
        rows = [stored(1), stored(2)]
        placed = {"devices": [record(n) for n in range(1, 6)], "sites": sites("harbor")}
        nb = Netbox()
        with self.assertRaisesRegex(ValueError, "add 3 devices to 2 active links"):
            importer(nb, rows).run(placed)
        self.assertEqual(nb.writes, [])
        report = importer(nb, rows, reviewed_additions=True).run(placed)
        self.assertEqual(report["created"]["devices"], 3)
        # What a half-finished run left over is no jump, and a first import has nothing to compare with.
        for known, devices in ((rows, placed["devices"][:4]), ([], placed["devices"])):
            with self.subTest(known=len(known)):
                report = importer(Netbox(), known).run(placed | {"devices": devices})
                self.assertEqual(report["held_back"], [])


class Completeness(unittest.TestCase):
    def test_loss_is_quarantined_before_any_write_even_with_replacements(self):
        linked = [
            {
                "id": i,
                "name": f"sw-{i}",
                "status": {"value": "active"},
                "custom_fields": {"orion_key": f"solarwinds:{i}"},
            }
            for i in range(2000)
        ]
        nb = Mock()
        with patch("netops.onboarding.every", side_effect=[[], [], [], linked]):
            importer = Import(nb, "solarwinds", ROOT)
        devices = [
            {"id": str(i), "name": row["name"], "blocking": ["not in start_with"]}
            for i, row in enumerate(linked)
        ]
        for batch in (
            devices[:180],
            devices[:1800],
            devices[:180] + [{"id": f"new-{i}"} for i in range(1820)],
        ):
            with (
                self.subTest(count=len(batch)),
                self.assertRaisesRegex(ValueError, "quarantined.*of 2000"),
            ):
                importer.run({"devices": batch, "sites": []})
        with self.assertRaisesRegex(ValueError, "duplicate"):
            importer.run({"devices": devices + devices[:1], "sites": []})
        with self.assertRaisesRegex(ValueError, "no devices"):
            importer.run({"devices": [], "sites": []})
        nb.write.assert_not_called()
        self.assertEqual(importer.run({"devices": devices, "sites": []})["not_in_source"], [])

    def test_first_import_has_reviewed_limits_before_filtering(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "onboarding.yml")
            path.write_text(
                "management_networks: [192.0.2.0/24]\nimport_bounds: {solarwinds: [1900, 2100]}\n"
            )
            for count in (180, 2101):
                with self.assertRaisesRegex(ValueError, "quarantined"):
                    onboard.check_count(path, "solarwinds", count)
            # A range for one source lets no other one write; a report needs none.
            onboard.check_count(path, "ion", 12)
            with self.assertRaisesRegex(ValueError, "no import_bounds"):
                onboard.check_count(path, "ion", 12, writing=True)
            path.write_text("management_networks: [10.0.0.0/7]\n")
            with self.assertRaisesRegex(ValueError, "specific networks"):
                onboard.networks(path)
            for limit in ("[true, 2100]", "[10, 9]", "[0, 0]"):
                path.write_text(
                    f"management_networks: [192.0.2.0/24]\nimport_bounds: {{solarwinds: {limit}}}\n"
                )
                with self.assertRaisesRegex(ValueError, "import_bounds"):
                    onboard.networks(path)
            for limit in ("{solarwinds: -1}", "{solarwinds: true}", "{orion: 5}"):
                path.write_text(f"management_networks: [192.0.2.0/24]\nimport_moves: {limit}\n")
                with self.assertRaisesRegex(ValueError, "import_moves"):
                    onboard.networks(path)

    def test_netbox_changing_between_two_pages_hides_no_row(self):
        """Somebody deletes a device that was already read, and adds one: by row numbers, 501 would never be seen."""
        table = set(range(1, 1101))

        def answer(method, path, params):
            limit = params["limit"]
            ids = sorted(pk for pk in table if pk >= params["start"])[:limit]
            page = {"count": None, "results": [{"id": pk} for pk in ids], "next": len(ids) == limit}
            table.discard(3)
            table.add(2000)
            return page

        rows = [row["id"] for row in every(Mock(api=answer), "dcim/devices")]
        self.assertEqual(rows, [*range(1, 1101), 2000])

    def test_a_netbox_that_cannot_page_by_id_is_refused(self):
        nb = Mock()
        first = {"count": None, "results": [{"id": 1}, {"id": 4}], "next": "more"}
        for second in (
            first,  # an older NetBox knows no `start` and repeats the first page
            first | {"results": [{"id": 7}, {"id": 6}]},
            first | {"results": []},
        ):
            nb.api.side_effect = [first, second]
            with self.subTest(second=second), self.assertRaisesRegex(ValueError, "last ID"):
                every(nb, "dcim/devices")
        nb.api.side_effect = [first, first | {"results": [], "next": None}]
        self.assertEqual(every(nb, "dcim/devices"), [{"id": 1}, {"id": 4}])
        self.assertEqual(nb.api.call_args.kwargs["params"]["start"], 5)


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

    def test_addresses_are_not_hostnames(self):
        result = self.run_import(
            node(1, Caption="192.0.2.1"),
            node(2, SysName="192.0.2.2", Caption="sw02.example.net"),
            node(3, Caption="2001:db8::3"),
        )
        devices = {d["id"]: d for d in result["devices"]}
        for key in ("1", "3"):
            self.assertIn("no usable device name", devices[key]["blocking"])
        self.assertEqual(devices["2"]["name"], "sw02")

    def test_rename_releases_old_name_and_reserves_new_one(self):
        a, b = {"id": 1, "name": "Old"}, {"id": 2, "name": "other"}
        with patch("netops.onboarding.every", side_effect=[[], [], [], [a, b]]):
            importer = Import(Mock(), "solarwinds", ROOT)
        importer.rename(a, "new")
        importer.rename(b, "new")
        self.assertEqual(b["name"], "other")
        importer.rename(b, "old")
        self.assertEqual(b["name"], "old")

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
