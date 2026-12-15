import os
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from netops import cameras, netdisco, topology, tracker
from netops.model import inventory, load

EX = Path("examples")
DEV = inventory(EX / "inventory.yml")
SAMPLE = EX / "observations.yml"


class Observations(unittest.TestCase):
    @patch.dict(os.environ, {"TRACKER_DEMO": "1"}, clear=True)
    def test_lookup_and_camera_exceptions(self):
        client = TestClient(tracker.create_app())
        self.assertEqual(client.get("/api/mac/not-valid").status_code, 422)
        result = client.get("/api/mac/0200.0000.0001")
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual([r["device"] for r in result.json()["results"]], ["leaf-01", "leaf-02"])
        self.assertFalse(client.get("/api/mac/020000000003").json()["results"])
        rows = client.get("/api/cameras").json()["results"]
        self.assertEqual(rows[0]["poe"]["watts"], "3.4")
        self.assertIn("check PoE", rows[1]["issues"])
        self.assertIn("no recent MAC observation", rows[1]["issues"])

    @patch.dict(
        os.environ,
        TRACKER_DEMO="0",
        TRACKER_DATA="examples",
        TRACKER_ISSUER="https://sso.example.org/realms/netops",
    )
    def test_readiness_distinguishes_database_failure_from_demo(self):
        client = TestClient(tracker.create_app())
        with patch("netops.netdisco.query", side_effect=tracker.Error("database offline")):
            self.assertEqual(client.get("/readyz").status_code, 503)
        with patch.dict(os.environ, {"TRACKER_DEMO": "1"}, clear=True):
            demo = TestClient(tracker.create_app())
            self.assertEqual(demo.get("/readyz").json(), {"status": "demo"})

    def test_recorder_identity_and_ports(self):
        xml = b"<PoeResponse><GetPortStatusesSuccess><PortStatus><Port>2</Port><StatusCode>4</StatusCode><Description>Power budget exceeded</Description></PortStatus></GetPortStatusesSuccess></PoeResponse>"
        self.assertEqual(cameras.ports(xml)[2]["code"], 4)
        with self.assertRaises(ValueError):
            cameras.ports("<PoeResponse><GeneralError/></PoeResponse>")
        with (
            patch.dict(os.environ, AXIS_NVR_01_USER="test", AXIS_NVR_01_PASSWORD="test"),
            patch("netops.cameras.request") as call,
        ):
            call.return_value.json.return_value = {"data": {"propertyList": {"SerialNumber": "wrong"}}}
            with self.assertRaises(ValueError):
                cameras.read_nvr("nvr-01", load(EX / "cameras.yml")["recorders"]["nvr-01"])
            self.assertEqual(call.call_count, 1)

    def test_moved_or_ambiguous_camera(self):
        now = datetime.now(UTC)
        key = "02:00:00:00:00:01"
        row = dict(
            mac=key, switch="192.0.2.9", port="Ethernet2", active=True, seen=now - timedelta(minutes=1)
        )
        sample = load(SAMPLE)
        sample["nodes"] = [dict(row, switch="192.0.2.5", active=False, seen=now), row]
        with patch("netops.cameras.load", side_effect=lambda p: sample if p == SAMPLE else load(p)):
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
            patch("netops.netdisco.query", return_value=rows) as query,
            patch("netops.cameras.read_nvr", return_value=load(SAMPLE)["recorders"]["nvr-01"]),
        ):
            report = cameras.report(DEV, EX / "cameras.yml")
        self.assertIsNone(report[0]["last"])
        self.assertTrue(report[1]["last"]["stale"])
        self.assertIn("no recent MAC observation", report[1]["issues"])
        self.assertEqual(query.call_count, 1)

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
