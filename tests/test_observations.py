import os
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from connectors.netdisco import connector
from netops import camera_sync
from netops_inventory import axis, cameras, endpoints, netdisco
from netops_inventory.model import inventory, load
from netops_inventory.placement import state

EX = Path("examples")
DEV = inventory(EX / "inventory.yml")
SAMPLE = EX / "observations.yml"


class Observations(unittest.TestCase):
    def test_ambiguous_local_time_is_not_a_fresh_sighting(self):
        row = {
            "switch": DEV[0].address,
            "port": "Gi1/0/1",
            "active": True,
            "seen": "2026-12-16T02:01:01",
            "mac": "02:00:00:00:00:01",
        }
        with self.assertRaisesRegex(ValueError, "time zone"):
            netdisco.sightings({row["mac"]: None}, DEV, {"nodes": [row]})

    def test_lookup_and_camera_exceptions(self):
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
        ahead = sighting("02:00:00:00:00:02", "Ethernet1", age=timedelta(days=-1))
        with (
            database(SIGHTINGS=[ahead]),
            patch(
                "netops_inventory.axis.read_nvr",
                side_effect=lambda name, _: load(SAMPLE)["recorders"][name] if name == "nvr-01" else [],
            ),
        ):
            report = cameras.report(DEV, EX / "cameras.yml", reader=connector)
        self.assertIsNone(report[0]["last"])
        self.assertTrue(report[1]["last"]["stale"])
        self.assertIn("no recent MAC observation", report[1]["issues"])


CAMERA, OTHER = "02:00:00:00:00:01", "02:00:00:00:00:99"
PIN = {"netbox_id": 7, "camera_role_id": 4, "camera_type_id": 5}


def sighting(mac, port, switch="192.0.2.5", age=timedelta(minutes=5)):
    """A row of Netdisco's `node` table, as the connector's queries return it."""
    return {
        "node.mac": mac,
        "node.switch": switch,
        "node.port": port,
        "node.vlan": "20",
        "node.time_last": datetime.now(UTC) - age,
    }


def neighbor(port, address, uplink=False, name=None, macs=(), switch="192.0.2.5"):
    """A port with an LLDP or CDP neighbor. Netdisco calls every one of them an uplink, a camera's too."""
    return {
        "switch": switch,
        "port": port,
        "uplink": uplink,
        "address": address,
        "name": name,
        "macs": list(macs),
    }


def database(**tables):
    """The connector's queries answered with `tables`; the others find nothing."""
    answers = {getattr(connector, name): rows for name, rows in tables.items()}
    return patch.object(connector, "_query", side_effect=lambda sql, **more: answers.get(sql, []))


class CameraPlaces(unittest.TestCase):
    def camera(self, **tables):
        row = {"mac": CAMERA, "address": "198.51.100.101", "issues": [], "expected": None}
        with database(**tables):
            return cameras.correlate(DEV, [row], reader=connector)[0]

    def published(self, row):
        """The camera fields a first sync writes for it."""
        row |= {"name": "west.Dock", "external_id": "c1", "serial": "S1", "match": "Reviewed"}
        return camera_sync.changes([row], {}, PIN, {"lab": 1})["create"][0]["custom_fields"]

    def test_a_camera_that_announces_itself_is_on_its_own_port(self):
        for announced in (
            neighbor("Ethernet5", "198.51.100.101"),
            neighbor("Ethernet5", "2001:db8::1", name="02-00-00-00-00-01"),
            neighbor("Ethernet5", "2001:db8::1", name="dock", macs=[CAMERA]),
        ):
            with self.subTest(announced):
                row = self.camera(
                    SIGHTINGS=[sighting(CAMERA, "Ethernet5")],
                    NEIGHBORS=[announced],
                    PORT_POWER=[],
                )
                self.assertEqual((row["issues"], state(row)), ([], "seen"))
                fields = self.published(row)
                self.assertEqual((fields["cam_switch"], fields["cam_port"]), ("leaf-01", "Ethernet5"))

    def test_an_unknown_neighbor_leaves_the_port_open(self):
        row = self.camera(
            SIGHTINGS=[sighting(CAMERA, "Ethernet5")],
            NEIGHBORS=[neighbor("Ethernet5", "198.51.100.77")],
        )
        self.assertEqual((row["issues"], state(row)), ([endpoints.NEIGHBOR], "review"))
        self.assertNotIn("cam_port", self.published(row))

    def test_a_port_to_a_switch_is_never_a_camera_port(self):
        row = self.camera(
            SIGHTINGS=[sighting(CAMERA, "Ethernet48")],
            NEIGHBORS=[neighbor("Ethernet48", "192.0.2.2", uplink=True)],
            EARLIER=[sighting(CAMERA, "Ethernet48")],
        )
        self.assertIsNone(row["last"])
        self.assertIn("transit observation only", row["issues"])
        self.assertEqual(state(row), "review")

    def test_a_shared_port_is_named_but_stays_published(self):
        row = self.camera(SIGHTINGS=[sighting(CAMERA, "Ethernet5"), sighting(OTHER, "Ethernet5")])
        self.assertEqual((row["issues"], state(row)), ([endpoints.SHARED], "seen"))
        fields = self.published(row)
        self.assertEqual((fields["cam_port"], fields["cam_issues"]), ("Ethernet5", endpoints.SHARED))

    def test_two_switches_that_have_it_now_are_no_answer(self):
        row = self.camera(
            SIGHTINGS=[sighting(CAMERA, "Ethernet5"), sighting(CAMERA, "Ethernet7", "192.0.2.9")]
        )
        self.assertEqual(state(row), "review")
        self.assertEqual(row["issues"], ["multiple active locations"])

    def test_the_limit_for_an_old_reading_is_that_of_the_endpoints(self):
        for minutes, limit, expected in (
            (20, "2400", "seen"),
            (50, "2400", "stale"),
            (50, "4800", "seen"),
        ):
            with self.subTest(minutes, limit=limit), patch.dict(os.environ, NETDISCO_MAX_AGE=limit):
                row = self.camera(
                    SIGHTINGS=[sighting(CAMERA, "Ethernet5", age=timedelta(minutes=minutes))]
                )
                self.assertEqual(state(row), expected)

    def test_an_unplugged_camera_keeps_the_last_port_it_was_on(self):
        row = self.camera(
            NEIGHBORS=[neighbor("Ethernet48", "192.0.2.2", uplink=True)],
            EARLIER=[
                sighting(CAMERA, "Ethernet3", age=timedelta(days=9)),
                sighting(CAMERA, "Ethernet5", age=timedelta(days=2)),
                sighting(CAMERA, "Ethernet48", age=timedelta(days=1)),
                sighting(CAMERA, "Ethernet1", "203.0.113.9", age=timedelta(hours=1)),
            ],
        )
        self.assertEqual((row["last"]["device"], row["last"]["port"]), ("leaf-01", "Ethernet5"))
        self.assertEqual((row["issues"], state(row)), (["no recent MAC observation"], "stale"))
