"""Camera publishing holds: addition limits, brownfield identity collisions and confirmed writes."""

import contextlib
import io
import os
import unittest
from unittest.mock import patch

import requests

from netops import Refused, camera_sync, change, cli, recorders
from netops_inventory import axis, registry
from netops_inventory.placement import Hold


class FakeNetBox:
    """The DCIM and IPAM reads and writes camera_sync makes, with NetBox's filter semantics."""

    def __init__(self):
        self.devices = {}
        self.macs = []
        self.addresses = []
        self.calls = []
        self.writes = []
        self.store = lambda row: row  # what NetBox keeps of a written device
        self.answer = lambda rows: rows  # what a write responds
        self.read_error = None

    def add(self, pk, name, serial="", **fields):
        self.devices[pk] = {
            "id": pk,
            "name": name,
            "serial": serial,
            "site": {"id": 1},
            "role": {"id": 4},
            "device_type": {"id": 5},
            "status": {"value": "inventory"},
            "custom_fields": fields,
        }

    def api(self, method, path, params=None, json=None):
        self.calls.append((method, path))
        if method != "GET":
            self.writes.append((method, json))
            return self.answer([self._write(body) for body in json])
        if path == "dcim/devices/1":
            return {"custom_fields": dict.fromkeys(camera_sync.FIELDS)}
        if path.startswith(("dcim/device-roles/", "dcim/device-types/")):
            return {}
        if "id" in params and self.read_error:
            raise self.read_error
        rows = {
            "dcim/devices": list(self.devices.values()),
            "dcim/mac-addresses": self.macs,
            "ipam/ip-addresses": self.addresses,
        }[path]
        for key, wanted in params.items():
            if key not in ("limit", "start", "fields"):
                rows = [row for row in rows if self._matches(row, key, wanted)]
        rows, limit = sorted(rows, key=lambda row: row["id"]), params["limit"]
        if "start" not in params:
            return {"count": len(rows), "next": len(rows) > limit or None, "results": rows[:limit]}
        # Like NetBox: a page that starts at an ID tells no total, and only a full one names a next page.
        rows = [row for row in rows if row["id"] >= params["start"]]
        return {"count": None, "next": len(rows) >= limit or None, "results": rows[:limit]}

    @staticmethod
    def _matches(row, key, wanted):
        if key == "id":
            return row["id"] in wanted
        if key == "cf_cam_recorder":
            return (row["custom_fields"].get("cam_recorder") or {}).get("id") == wanted
        values = [value.lower() for value in wanted]
        if key.startswith("cf_"):
            # Loose custom field filters match substrings.
            return any(v in (row["custom_fields"].get(key[3:]) or "").lower() for v in values)
        if key == "address":
            return row["address"].split("/")[0] in values
        return (row[{"name__ie": "name"}.get(key, key)] or "").lower() in values

    def _write(self, body):
        pk = body.get("id") or max(self.devices, default=100) + 1
        row = self.devices.get(pk) or {"id": pk, "serial": "", "custom_fields": {}}
        row = dict(row, custom_fields=dict(row["custom_fields"]))
        for key, value in body.items():
            if key in ("site", "role", "device_type"):
                row[key] = {"id": value}
            elif key == "status":
                row[key] = {"value": value, "label": value.title()}
            elif key == "custom_fields":
                for field, item in value.items():
                    if field == "cam_recorder":
                        item = {"id": item}
                    elif field == "cam_state":
                        item = {"value": item, "label": item.title()}
                    row["custom_fields"][field] = item
            else:
                row[key] = value
        self.devices[pk] = self.store(row)
        return self.devices[pk]


def camera(number, **overrides):
    return {
        "external_id": f"c{number:03}",
        "name": f"west.Dock-{number}",
        "serial": f"LAB{number:03}",
        "mac": f"02:00:00:00:00:{number:02x}",
        "address": f"192.0.2.{number}",
        "match": "Reviewed",
        "issues": [],
        "last": None,
    } | overrides


class CameraSync(unittest.TestCase):
    def setUp(self):
        self.pin = {
            "netbox_id": 1,
            "address": "198.51.100.10",
            "camera_role_id": 4,
            "camera_type_id": 5,
            "camera_sites": ["lab"],
            "camera_max_additions": 100,
        }
        self.entries = {"recorders": {"west": self.pin}}
        self.nb = FakeNetBox()
        self.rows = [camera(1)]
        for patcher in (
            patch.dict(os.environ, UPDATER_DSN="reader"),
            patch.object(recorders, "verify", return_value={"conflicts": []}),
            patch.object(camera_sync, "_sites", return_value={"lab": 1}),
            patch.object(
                camera_sync.cameras,
                "sources",
                return_value={"west": {"status": "Available", "checked": "2026-01-01T00:00:00+00:00"}},
            ),
            patch.object(camera_sync.cameras, "observations", side_effect=lambda *_, **__: self.rows),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def plan(self):
        return camera_sync.plan(self.nb, [], self.entries, "west")

    def preflight(self):
        return camera_sync.preflight(self.nb, [], self.entries, "west")

    def publish(self, document=None):
        document = document or self.plan()
        camera_sync.publish(self.nb, document, change.digest(document))

    def test_additions_need_a_reviewed_limit(self):
        self.rows = [camera(1), camera(2)]
        for limit, reason in ((None, "review camera_max_additions"), (0, "exceed"), (1, "exceed")):
            with self.subTest(limit=limit):
                self.pin.pop("camera_max_additions", None)
                if limit is not None:
                    self.pin["camera_max_additions"] = limit
                with self.assertRaisesRegex(Refused, reason):
                    self.plan()
                report = self.preflight()
                self.assertTrue(report["blocked"])
                self.assertEqual(report["create"], 2)
                self.assertIn(reason, report["reason"])
        self.assertFalse(self.nb.writes)
        self.pin["camera_max_additions"] = 2
        self.publish()
        # Changes to cameras already linked are not additions.
        del self.pin["camera_max_additions"]
        self.rows = [camera(1, name="west.Gate"), camera(2)]
        self.assertFalse(self.preflight()["blocked"])
        self.assertEqual(len(self.plan()["update"]), 1)

    def test_limit_must_be_a_reviewed_count(self):
        for invalid in (-1, True, "5", 1.5, None):
            with self.subTest(limit=invalid), self.assertRaisesRegex(ValueError, "max_additions"):
                registry.validate({"recorders": {"west": dict(self.pin, camera_max_additions=invalid)}})
        registry.validate({"recorders": {"west": dict(self.pin, camera_max_additions=0)}})

    def test_brownfield_identity_holds_without_adoption(self):
        row = self.rows[0]
        assigned = {"assigned_object_type": "dcim.interface", "assigned_object": {"device": {"id": 9}}}
        # What NetBox answers for these two names no device.
        virtual = {
            "assigned_object_type": "virtualization.vminterface",
            "assigned_object": {"id": 7, "virtual_machine": {"id": 2}},
        }
        group = {"assigned_object_type": "ipam.fhrpgroup", "assigned_object": {"id": 8, "group_id": 10}}
        cases = {
            "name": lambda: self.nb.add(9, row["name"].upper()),
            "device serial": lambda: self.nb.add(9, "asset", serial=row["serial"].lower()),
            "other recorder serial": lambda: self.nb.add(
                9, "annex", cam_recorder={"id": 2}, cam_serial=row["serial"]
            ),
            "camera field MAC": lambda: self.nb.add(9, "annex", cam_mac=row["mac"].upper()),
            "interface MAC": lambda: self.nb.macs.append(
                {"id": 3, "mac_address": row["mac"].upper()} | assigned
            ),
            "assigned IP": lambda: self.nb.addresses.append(
                {"id": 3, "address": row["address"] + "/24"} | assigned
            ),
            "MAC of a virtual machine": lambda: self.nb.macs.append(
                {"id": 3, "mac_address": row["mac"].upper()} | virtual
            ),
            "IP of a redundancy group": lambda: self.nb.addresses.append(
                {"id": 3, "address": row["address"] + "/24"} | group
            ),
            "camera field IP": lambda: self.nb.add(9, "annex", cam_ip=row["address"]),
        }
        for case, arrange in cases.items():
            with self.subTest(case=case):
                self.nb.devices, self.nb.macs, self.nb.addresses = {}, [], []
                arrange()
                report = self.preflight()
                self.assertTrue(report["blocked"])
                self.assertIn("reconcile ownership", report["reason"])
                with self.assertRaisesRegex(Hold, "reconcile ownership"):
                    self.plan()
        self.assertFalse(self.nb.writes)

    def test_the_command_says_which_record_stops_it(self):
        self.nb.add(9, "asset", serial="LAB001")
        argv = ["netops", "--inventory", "examples/inventory.yml", "camera-sync", "cameras.yml", "west"]
        said = io.StringIO()
        with (
            patch("sys.argv", argv),
            patch("netops.commands.cameras.netbox.NetBox", return_value=self.nb),
            patch("netops.commands.cameras.registry.read", return_value=self.entries),
            contextlib.redirect_stderr(said),
        ):
            self.assertEqual(cli.main(), 1)
        self.assertEqual(
            said.getvalue(),
            "camera-sync refused: Proposed camera serial is already recorded on NetBox device 9;"
            " reconcile ownership before import\n",
        )

    def test_identity_newly_learned_by_a_linked_camera_is_checked(self):
        self.rows = [camera(1, mac=None, serial=None)]
        self.publish()
        self.nb.add(9, "asset", serial="LAB001")
        self.rows = [camera(1, mac=None)]
        with self.assertRaisesRegex(Hold, "serial is already recorded"):
            self.plan()

    def test_similar_or_unassigned_records_are_not_collisions(self):
        self.nb.add(9, "annex", cam_ip="192.0.2.100", cam_serial="LAB0010")
        unassigned = {"assigned_object_type": None, "assigned_object": None}
        self.nb.macs.append({"id": 3, "mac_address": self.rows[0]["mac"]} | unassigned)
        self.nb.addresses.append({"id": 3, "address": "192.0.2.1/24"} | unassigned)
        self.assertFalse(self.preflight()["blocked"])

    def test_address_released_by_the_same_plan_can_be_reused(self):
        self.publish()
        self.rows = [camera(1, address="192.0.2.50"), camera(2, address="192.0.2.1")]
        document = self.plan()
        self.assertEqual((len(document["create"]), len(document["update"])), (1, 1))
        self.rows = [camera(1), camera(2, address="192.0.2.1")]
        with self.assertRaisesRegex(Hold, "IP is already recorded"):
            self.plan()

    def test_publishing_never_reads_a_recorder_directly(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(axis, "read_nvr") as nvr:
            with self.assertRaisesRegex(Hold, "no direct NVR fallback"):
                self.plan()
            self.assertTrue(self.preflight()["blocked"])
            nvr.assert_not_called()
        self.assertFalse(self.nb.calls)

    def test_each_batch_is_read_back_before_the_next(self):
        self.rows = [camera(number) for number in range(1, 52)]
        self.publish()
        sequence = [method for method, path in self.nb.calls if path == "dcim/devices"]
        first = sequence.index("POST")
        self.assertEqual(sequence[first:], ["POST", "GET", "POST", "GET"])
        repeat = self.plan()
        self.assertFalse(repeat["create"] or repeat["update"])

    def test_unconfirmed_write_holds_without_retry(self):
        self.rows = [camera(number) for number in range(1, 52)]

        def lost(rows):
            raise requests.Timeout("token=do-not-print")

        def dropped(row):
            row["custom_fields"].pop("cam_ip", None)
            return row

        def moved(row):
            return dict(row, site={"id": 2})

        for case, fault, reason in (
            ("response lost", {"answer": lost}, "Timeout"),
            ("partial response", {"answer": lambda rows: rows[:-1]}, "ValueError"),
            ("field not stored", {"store": dropped}, "differs on cam_ip"),
            ("NetBox field differs", {"store": moved}, "differs on site"),
            ("readback failed", {"read_error": RuntimeError("HTTP 502")}, "RuntimeError"),
        ):
            with self.subTest(case=case):
                self.nb = FakeNetBox()
                document = self.plan()
                vars(self.nb).update(fault)
                with self.assertRaisesRegex(Refused, reason) as held:
                    self.publish(document)
                self.assertIn("after 0 confirmed batches", str(held.exception))
                self.assertNotIn("do-not-print", str(held.exception))
                self.assertEqual([method for method, _ in self.nb.writes], ["POST"])

    def test_update_is_read_back_with_recorder_ownership(self):
        self.publish()
        self.rows = [camera(1, name="west.Gate")]
        document = self.plan()

        def rehomed(row):
            row["custom_fields"]["cam_recorder"] = {"id": 2}
            return row

        self.nb.store = rehomed
        with self.assertRaisesRegex(Refused, "update batch unconfirmed.*differs on cam_recorder"):
            self.publish(document)
        self.assertEqual([method for method, _ in self.nb.writes], ["POST", "PATCH"])


if __name__ == "__main__":
    unittest.main()
