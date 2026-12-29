import unittest
from datetime import date
from pathlib import Path

from netops import catalog
from netops.hardware import Completion
from netops_inventory.model import PLATFORMS, Device

LIBRARY = Path(__file__).resolve().parents[1] / "catalog"
TODAY = date(2026, 12, 24)


class NetBox:
    """Just enough of netops.netbox.NetBox: rows to read, and what was written."""

    def __init__(self, *devices, interfaces=()):
        self.rows = {"dcim/devices": list(devices), "dcim/interfaces": list(interfaces)}
        self.writes = []

    def api(self, method, path, params):
        return {"count": len(self.rows[path]), "results": self.rows[path], "next": None}

    def write(self, method, path, body):
        self.writes.append((path, body))

    def hardware(self, row):
        return f"type {row['slug']}"

    def ensure(self, path, body, **query):
        return {"id": f"new {body['slug']}"}


def record(text="Cisco Catalyst 9300", slug="cisco-cisco-catalyst-9300", **values):
    return {
        "id": 1,
        "name": "access-01",
        "serial": "",
        "device_type": {"slug": slug, "model": text},
        "custom_fields": {"orion_model": text},
        "tags": [],
        "site": {"slug": "hq"},
        "status": {"value": "active"},
    } | values


def said(model="C9300-48P", **values):
    return {"model": model, "serial": "S1", "firmware": "17.12.4", "checked": "2026-12-24"} | values


class Complete(unittest.TestCase):
    def run_for(self, nb, facts, ports=()):
        device = Device("access-01", "192.0.2.1", "ios", "hq", "access", "Cisco Catalyst 9300", None)
        report = Completion(nb, LIBRARY, TODAY).run(
            [device], {"access-01": facts} if facts else {}, {"192.0.2.1": list(ports)}
        )
        changed = dict(nb.writes)
        return report, changed.get("dcim/devices/1", {}), changed.get("dcim/interfaces", [])

    def test_a_name_that_exists_twice_is_told_apart_by_its_site(self):
        for status in "planned", "active":
            with self.subTest(status):
                other = record(id=2, site={"slug": "branch"}, status={"value": status})
                nb = NetBox(record(), other)
                _, change, _ = self.run_for(nb, said())
                self.assertEqual(change["serial"], "S1")
                self.assertNotIn("dcim/devices/2", dict(nb.writes))
        other["serial"] = "S1"
        report, change, _ = self.run_for(NetBox(record(), other), said())
        self.assertEqual(change, {})
        self.assertEqual(report["differences"][0]["netbox"], "already on access-01 (branch)")

    def test_a_switch_that_is_not_active_is_left_alone(self):
        _, change, ports = self.run_for(NetBox(record(status={"value": "planned"})), said())
        self.assertEqual((change, ports), ({}, []))

    def test_a_vague_import_becomes_the_exact_model_with_its_real_ports(self):
        report, change, ports = self.run_for(
            NetBox(record()), said(), ["GigabitEthernet1/0/1", "GigabitEthernet2/0/1", "Port-channel1"]
        )
        self.assertEqual(
            change,
            {
                "serial": "S1",
                "custom_fields": {"firmware": "17.12.4"},
                "device_type": "type cisco-c9300-48p",
            },
        )
        # The second stack member may be another model: its port type is not guessed.
        self.assertEqual(
            [(p["name"], p["type"]) for p in ports],
            [
                ("GigabitEthernet1/0/1", "1000base-t"),
                ("GigabitEthernet2/0/1", "other"),
                ("Port-channel1", "lag"),
            ],
        )
        self.assertEqual(report["models_not_in_the_library"], {})

    def test_before_netdisco_read_it_the_model_gives_the_ports(self):
        _, _, ports = self.run_for(NetBox(record()), said())
        self.assertIn("GigabitEthernet1/0/48", [port["name"] for port in ports])

    def test_a_model_nobody_described_keeps_its_exact_name_and_gets_the_reported_ports(self):
        report, change, ports = self.run_for(
            NetBox(record()), said("C9300-48P-XYZ"), ["GigabitEthernet1/0/1"]
        )
        self.assertEqual(change["device_type"], "new cisco-c9300-48p-xyz")
        self.assertEqual([port["type"] for port in ports], ["other"])
        self.assertEqual(report["models_not_in_the_library"], {"C9300-48P-XYZ": 1})

    def test_what_somebody_chose_is_reported_not_changed(self):
        mine = record("Catalyst 9300-24T", "cisco-c9300-24t", serial="S1", custom_fields={})
        report, change, _ = self.run_for(NetBox(mine), said())
        self.assertNotIn("device_type", change)
        self.assertEqual(report["differences"][0]["what"], "model")

    def test_another_switch_at_the_address_changes_nothing(self):
        report, change, ports = self.run_for(NetBox(record(serial="OLD")), said(), ["X1"])
        self.assertEqual((change, ports), ({}, []))
        self.assertEqual(report["differences"][0]["switch"], "S1")

    def test_a_serial_number_belongs_to_one_device(self):
        other = record() | {"id": 2, "name": "access-02", "serial": "S1"}
        report, change, _ = self.run_for(NetBox(record(), other), said())
        self.assertEqual(change, {})
        self.assertIn("already on access-02", report["differences"][0]["netbox"])

    def test_a_second_run_writes_nothing(self):
        done = record(
            "Catalyst 9300-48P",
            "cisco-c9300-48p",
            serial="S1",
            custom_fields={"orion_model": "Cisco Catalyst 9300", "firmware": "17.12.4"},
        )
        have = [{"id": 5, "name": "GigabitEthernet1/0/1", "device": {"id": 1}}]
        nb = NetBox(done, interfaces=have)
        report, _, _ = self.run_for(nb, said(), ["GigabitEthernet1/0/1"])
        self.assertEqual((nb.writes, report["completed"]), ([], []))

    def test_a_switch_netbox_pushes_to_gets_no_ports_behind_its_back(self):
        nb = NetBox(record(serial="S1", tags=[{"slug": "netbox-managed"}]))
        self.assertEqual(self.run_for(nb, said(), ["GigabitEthernet1/0/1"])[2], [])

    def test_old_or_missing_answers_wait(self):
        for facts in (None, said(checked="2026-12-01"), said(checked="2026-12-25")):
            nb = NetBox(record())
            self.assertEqual(self.run_for(nb, facts)[0]["not_read_yet"], ["access-01"])
            self.assertEqual(nb.writes, [])


class Library(unittest.TestCase):
    def test_a_text_names_a_model_only_when_it_is_exact(self):
        for platform, text, wanted in (
            ("ios", "Cisco Catalyst 9300-48P Switch", "cisco-c9300-48p"),
            ("ios", "WS-C2960X-48FPD-L", "cisco-ws-c2960x-48fpd-l"),
            ("ios", "Cisco Catalyst 9300", None),
            ("ios", "C9300-48P-XYZ", None),
            ("eos", "Arista DCS-7050SX3-48YC8-F", "arista-dcs-7050sx3-48yc8-f"),
            ("eos", "vEOS", "arista-veos"),
        ):
            with self.subTest(text):
                row = catalog.mentioned(LIBRARY, platform, text)
                self.assertEqual(row and row["slug"], wanted)

    def test_one_part_number_for_two_models_is_no_answer(self):
        self.assertEqual(len(catalog.models(LIBRARY, "Cisco")["cbs250-24t-4g"]), 2)
        self.assertIsNone(catalog.exact(LIBRARY, "ios", "CBS250-24T-4G"))

    def test_every_platform_finds_the_models_of_its_maker(self):
        for platform in PLATFORMS:
            maker = catalog.vendor(platform)
            rows = [row for rows in catalog.models(LIBRARY, maker).values() for row in rows]
            self.assertEqual({row["manufacturer"] for row in rows}, {maker}, platform)


if __name__ == "__main__":
    unittest.main()
