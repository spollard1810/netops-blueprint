import os
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from netops import dispatch, inbox, topology
from netops_inventory import axis, cameras, netdisco
from netops_inventory.model import inventory, load

EX = Path("examples")
DEV = inventory(EX / "inventory.yml")
SAMPLE = EX / "observations.yml"


class Observations(unittest.TestCase):
    def test_duplicate_name_only_blocks_ambiguous_switch(self):
        batch = []
        rows = []
        for i, device in enumerate(DEV[:2], start=1):
            batch.append(({"lease": i}, inbox.Target(device, {"serial": str(i)}, "macsuck")))
            rows.append(
                {
                    "name": device.name,
                    "serial": str(i),
                    "status": {"value": "active"},
                    "site": {"slug": device.site},
                    "role": {"slug": device.role},
                    "device_type": {"model": device.model},
                    "tags": [{"slug": "netdisco-approved"}],
                    "primary_ip4": {"address": device.address + "/32"},
                }
            )
        with patch("netops.dispatch.NetBox") as api:
            page = {"count": 3, "next": None, "results": [*rows, rows[0]]}
            api.return_value.api.return_value = page
            self.assertEqual(dispatch._eligible(batch), {2})
            page["next"] = "more"
            with self.assertRaises(ValueError):
                dispatch._eligible(batch)

    def test_ambiguous_local_time_is_not_a_fresh_sighting(self):
        row = {
            "switch": DEV[0].address,
            "port": "Gi1/0/1",
            "active": True,
            "seen": "2026-12-16T02:01:01",
            "mac": "02:00:00:00:00:01",
        }
        with self.assertRaisesRegex(ValueError, "time zone"):
            netdisco.sightings([row["mac"]], DEV, {"nodes": [row]})

    def test_lookup_and_camera_exceptions(self):
        self.assertEqual(
            [r["device"] for r in netdisco.history("0200.0000.0001", DEV, SAMPLE)],
            ["leaf-01", "leaf-02"],
        )
        rows = cameras.report(DEV, EX / "cameras.yml", SAMPLE)
        self.assertEqual(rows[0]["match"], "Reviewed")
        self.assertEqual(rows[2]["match"], "Netdisco IP")
        self.assertEqual(rows[2]["last"]["port"], "Ethernet3")
        self.assertIn("no recent MAC observation", rows[1]["issues"])

    def test_recorder_serial_pin_stops_wrong_recorder(self):
        with (
            patch.dict(os.environ, AXIS_NVR_01_USER="test", AXIS_NVR_01_PASSWORD="test"),
            patch("netops_inventory.axis.request") as call,
        ):
            call.return_value.json.return_value = {"data": {"propertyList": {"SerialNumber": "wrong"}}}
            with self.assertRaises(ValueError):
                axis.read_nvr("nvr-01", load(EX / "cameras.yml")["recorders"]["nvr-01"])
            self.assertEqual(call.call_count, 1)

    def test_moved_or_ambiguous_camera(self):
        now = datetime.now(UTC)
        key = "02:00:00:00:00:01"
        row = dict(
            mac=key, switch="192.0.2.9", port="Ethernet2", active=True, seen=now - timedelta(minutes=1)
        )
        sample = load(SAMPLE)
        sample["nodes"] = [dict(row, switch="192.0.2.5", active=False, seen=now), row]
        with patch(
            "netops_inventory.cameras.load", side_effect=lambda p: sample if p == SAMPLE else load(p)
        ):
            report = cameras.report(DEV, EX / "cameras.yml", SAMPLE)
            self.assertEqual(report[0]["issues"], ["unexpected switch port"])
            self.assertEqual(report[0]["last"]["device"], "leaf-02")
            sample["nodes"].append(dict(row, port="Ethernet3"))
            self.assertIn(
                "multiple active locations",
                cameras.report(DEV, EX / "cameras.yml", SAMPLE)[0]["issues"],
            )

    def test_camera_batch_preserves_missing_and_stale_sightings(self):
        now = datetime.now(UTC)
        rows = [
            dict(
                mac="02:00:00:00:00:02",
                switch="192.0.2.5",
                port="Ethernet1",
                active=True,
                seen=now + timedelta(days=1),
            )
        ]
        with (
            patch("netops_inventory.netdisco.query", side_effect=[rows, []]) as query,
            patch(
                "netops_inventory.axis.read_nvr",
                side_effect=lambda name, _: load(SAMPLE)["recorders"][name] if name == "nvr-01" else [],
            ),
        ):
            report = cameras.report(DEV, EX / "cameras.yml")
        self.assertIsNone(report[0]["last"])
        self.assertTrue(report[1]["last"]["stale"])
        self.assertIn("no recent MAC observation", report[1]["issues"])
        self.assertEqual(query.call_count, 2)

    def test_deterministic_diagram_and_override(self):
        links = netdisco.neighbors(DEV, SAMPLE)
        options = load(EX / "layout.yml")
        options["hide"] = [links[0]]
        text = topology.diagram(DEV, links, options)
        self.assertIn("Lab Core", text)
        self.assertNotIn("Ethernet1/1", text)
        self.assertIn("Ethernet1/2", text)
        self.assertEqual(len(links), 2)
        with self.assertRaises(ValueError):
            topology.checked(DEV, links * 2)
        with self.assertRaises(ValueError):
            topology.diagram(DEV, links, {"labels": {"leaf-01": 'bad"]'}})

    @patch("netops.topology.NetBox")
    def test_reject_changed_endpoint_ids(self, client):
        links = netdisco.neighbors(DEV, SAMPLE)[:1]
        api = client.return_value
        api.one.side_effect = [
            {"name": name, "id": i, "cable": None}
            for i, name in enumerate(links[0]["a"] + links[0]["b"])
        ]
        with self.assertRaisesRegex(ValueError, "changed after approval"):
            topology.cables(DEV, links, apply=True, expected=[])
        api.write.assert_not_called()

    @patch("netops.topology.NetBox")
    def test_existing_cable_conflict(self, client):
        links = netdisco.neighbors(DEV, SAMPLE)
        api = client.return_value
        api.one.side_effect = [
            {"name": name, "id": i, "cable": {"id": i}}
            for i, name in enumerate(links[0]["a"] + links[0]["b"])
        ]
        with self.assertRaises(ValueError):
            topology.cables(DEV, links, True)
        api.write.assert_not_called()
