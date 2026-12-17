import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from netops import camera_sync, change, recorders
from netops_inventory import axis, cameras, registry, setup, updater
from netops_inventory.model import inventory
from netops_inventory.placement import Hold


class RecorderPolicy(unittest.TestCase):
    def test_git_proposal_preserves_registry_and_rejects_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "registry.yml"
            path.write_text("recorders: {}\n")
            result = setup.enroll(path, "west", "198.51.100.24", None, 47)
            self.assertEqual(result["recorders"]["west"], {"address": "198.51.100.24", "netbox_id": 47})
            self.assertEqual(registry.read(path)["recorders"], {})
            path.write_text("recorders:\n  east: {address: 192.0.2.1}\n  east: {address: 192.0.2.2}\n")
            with self.assertRaisesRegex(ValueError, "duplicate YAML"):
                registry.read(path)
        devices = inventory(Path("examples/inventory.yml"))
        approved = {"address": "198.51.100.15", "serial": "ABC", "netbox_id": 11}
        for update in [
            {"serial": "ABC"},
            {"netbox_id": 11},
            {"netbox_id": True},
            {"netbox_id": 0},
            {"address": devices[0].address},
            {"address": approved["address"]},
            {"address": "::1"},
            {"address": "fe80::1%eth0"},
            {"password": "forbidden"},
            {"address": "https://other.invalid"},
        ]:
            with self.subTest(update=update), self.assertRaises(ValueError):
                registry.validate(
                    {"recorders": {"east": approved, "west": {"address": "198.51.100.20"} | update}},
                    devices,
                )

    @patch("netops.recorders.NetBox")
    def test_netbox_batches_match_by_id_and_detect_drift(self, client):
        pins = {
            f"nvr-{i}": {"address": f"192.0.2.{i}", "netbox_id": i, "serial": f"S{i}"}
            for i in range(1, 52)
        }

        def listing(method, path, params):
            self.assertEqual((method, path), ("GET", "dcim/devices"))
            rows = [
                {
                    "id": i,
                    "name": f"nvr-{i}",
                    "status": {"value": "active"},
                    "serial": f"S{i}",
                    "primary_ip4": {"address": f"192.0.2.{i}/24"},
                }
                for i in reversed(params["id"])
            ]
            return {"next": None, "count": len(rows), "results": rows}

        api = client.return_value.api
        api.side_effect = listing
        self.assertEqual(recorders.verify(pins), {"checked": 51, "conflicts": []})
        self.assertEqual(api.call_count, 2)
        pins["nvr-51"].update(address="192.0.2.253", serial="replaced")
        self.assertEqual(
            recorders.verify(pins)["conflicts"],
            [{"recorder": "nvr-51", "fields": ["address", "serial"]}],
        )
        api.side_effect = None
        api.return_value = {"count": 1, "next": None, "results": []}
        with self.assertRaises(ValueError):
            recorders.verify(pins)
        with self.assertRaises(ValueError):
            recorders.verify({"west": {"address": "198.51.100.10"}})

    def test_updater_only_exposes_current_approved_identities(self):
        now = datetime.now(UTC)
        pins = {"west": {"address": "198.51.100.10", "serial": "S1"}}
        row = {
            "recorder": "west",
            **pins["west"],
            "checked": now,
            "items": [
                {"external_id": "c-1", "name": "Dock", "address": "192.0.2.100", "opaque": "omit"}
            ],
        }
        current = updater.snapshots(pins, [row, dict(row, recorder="unknown")], now)
        self.assertEqual(list(current), ["west"])
        self.assertEqual(
            current["west"]["items"],
            [{"external_id": "c-1", "name": "west.Dock", "address": "192.0.2.100", "serial": None}],
        )
        self.assertEqual(
            updater.snapshots(pins, [dict(row, items=[])], now)["west"]["status"], "Available"
        )
        self.assertEqual(
            updater.snapshots(pins, [row], now + timedelta(minutes=11))["west"]["status"], "Cached"
        )
        for update in [
            {"address": "192.0.2.77"},
            {"serial": "S2"},
            {"items": row["items"] * 2},
            {"checked": now + timedelta(seconds=30)},
        ]:
            result = updater.snapshots(pins, [row | update], now)["west"]
            self.assertEqual((result["status"], result["items"]), ("Unavailable", []))
        with self.assertRaises(ValueError):
            updater.snapshots(pins, [row, row], now)

    def test_incremental_projection_and_ownership(self):
        pin = {"netbox_id": 7, "camera_role_id": 4, "camera_type_id": 5}
        rows = cameras.report(
            inventory(Path("examples/inventory.yml")),
            Path("examples/cameras.yml"),
            Path("examples/observations.yml"),
        )
        row = rows[0]
        created = camera_sync.changes([row], {}, pin, {"lab": 1})["create"][0]
        fields = created["custom_fields"]
        self.assertEqual(
            (fields["cam_switch"], fields["cam_port"], fields["cam_power"]),
            ("leaf-01", "Ethernet1", "deliveringPower"),
        )
        existing = {row["external_id"]: dict(created, id=45, site={"id": 1}, role={"id": 4})}
        self.assertFalse(camera_sync.changes([row], existing, pin, {"lab": 1})["update"])
        self.assertEqual(
            camera_sync.changes([], existing, pin, {"lab": 1})["missing"], [row["external_id"]]
        )
        earlier = dict(row, last=dict(row["last"], port="Ethernet2", seen="2025-12-01T10:00:00+00:00"))
        self.assertFalse(camera_sync.changes([earlier], existing, pin, {"lab": 1})["update"])
        renamed = dict(row, name="west.Renamed", last=None)
        patch_body = camera_sync.changes([renamed], existing, pin, {"lab": 1})["update"][0]
        self.assertEqual(patch_body["name"], "west.Renamed")
        self.assertNotIn("cam_port", patch_body["custom_fields"])
        with self.assertRaises(ValueError):
            camera_sync.changes([dict(row, serial="NEW")], existing, pin, {"lab": 1})
        with self.assertRaises(ValueError):
            camera_sync.publish(None, {"url": "different"}, change.digest({"url": "original"}))

    def test_camera_observation_states_and_conflicting_locations(self):
        pin = {"netbox_id": 7, "camera_role_id": 4, "camera_type_id": 5}
        last = {
            "seen": datetime.now(UTC).isoformat(),
            "active": True,
            "device": "sw-1",
            "port": "Gi1",
            "vlan": 20,
        }
        row = {
            "name": "west.Dock",
            "external_id": "1",
            "serial": None,
            "mac": "02:00:00:00:00:01",
            "match": "Reviewed",
            "address": None,
            "issues": [],
            "last": last,
        }
        for change_set, state in [
            ({}, "seen"),
            ({"last": None}, "unmapped"),
            ({"last": dict(last, stale=True)}, "stale"),
            ({"last": dict(last, active=False)}, "stale"),
            (
                {
                    "last": dict(last, attachment="wireless"),
                    "issues": ["wireless association, not a switch port"],
                },
                "seen",
            ),
            ({"last": None, "issues": ["transit observation only"]}, "review"),
            ({"mac": None, "issues": ["ambiguous IP mapping", "no verified MAC mapping"]}, "review"),
            ({"issues": ["unexpected switch port"]}, "review"),
            ({"last": dict(last, seen=(datetime.now(UTC) + timedelta(days=1)).isoformat())}, "review"),
        ]:
            with self.subTest(change_set=change_set):
                fields = camera_sync.changes([row | change_set], {}, pin, {"lab": 1})["create"][0][
                    "custom_fields"
                ]
                self.assertEqual(fields["cam_state"], state)
        created = camera_sync.changes([row], {}, pin, {"lab": 1})["create"][0]
        current = {"1": dict(created, id=4, site={"id": 1}, role={"id": 4})}
        conflict = dict(row, last=dict(last, port="Gi2"), issues=["multiple active locations"])
        update = camera_sync.changes([conflict], current, pin, {"lab": 1})["update"][0]["custom_fields"]
        self.assertEqual(update, {"cam_issues": "multiple active locations", "cam_state": "review"})

    def test_approved_multi_site_assignment_and_conflicts(self):
        sites = {"harbor": 1, "summit": 2}
        pin = dict(
            netbox_id=1,
            address="192.0.2.20",
            camera_sites=list(sites),
            camera_role_id=4,
            camera_type_id=5,
        )
        entries = {"recorders": {"west": pin}}
        now = datetime.now(UTC)
        item = dict(external_id="c1", name="Gate", site="summit", serial="LAB1")
        source = dict(recorder="west", address=pin["address"], checked=now, items=[item])
        snapshot = updater.snapshots(entries["recorders"], [source], now)
        row = cameras.inventory_rows(entries, snapshot, {})[0]
        create = camera_sync.changes([row], {}, pin, sites)["create"][0]
        self.assertEqual(create["site"], 2)
        existing = {"c1": dict(create, site={"id": 2}, role={"id": 4}, id=99)}
        unassigned = dict(row, site=None)
        self.assertFalse(camera_sync.changes([unassigned], existing, pin, sites)["update"])
        with self.assertRaisesRegex(Hold, "Multi-site"):
            camera_sync.changes([unassigned], {}, pin, sites)
        with self.assertRaisesRegex(Hold, "Existing physical site"):
            camera_sync.changes([dict(row, site="harbor")], existing, pin, sites)
        with self.assertRaisesRegex(Hold, "outside approved"):
            camera_sync.changes([dict(row, site="other")], {}, pin, sites)
        entries["cameras"] = {"c1": {"recorder": "west", "site": "harbor"}}
        with self.assertRaisesRegex(Hold, "disagree"):
            camera_sync.changes(cameras.inventory_rows(entries, snapshot, {}), {}, pin, sites)
        item.pop("site")
        source2 = updater.snapshots(entries["recorders"], [source], now)
        assigned = cameras.inventory_rows(entries, source2, {})
        self.assertEqual(camera_sync.changes(assigned, {}, pin, sites)["create"][0]["site"], 1)
        for invalid in ([], ["harbor", "harbor"], ["summit"], ["*"], "harbor"):
            with self.subTest(scope=invalid), self.assertRaises(ValueError):
                registry.validate(dict(entries, recorders={"west": dict(pin, camera_sites=invalid)}))

    def test_unapproved_site_scope_blocks_preflight(self):
        with patch.dict(os.environ, UPDATER_DSN="reader"):
            report = camera_sync.preflight(
                None,
                [],
                {
                    "recorders": {
                        "west": {
                            "address": "192.0.2.5",
                            "netbox_id": 1,
                            "camera_role_id": 2,
                            "camera_type_id": 3,
                        }
                    }
                },
                "west",
            )
        self.assertTrue(report["blocked"])
        self.assertIn("physical site", report["reason"])

    def test_roster_shrink_blocks_other_updates_even_with_digest(self):
        document = {"create": [{"name": "nvr.New"}], "update": [], "missing": ["c01"]}
        with self.assertRaisesRegex(Hold, "roster shrank"):
            camera_sync.publish(None, document, change.digest(document))

    def test_preflight_never_contacts_recorders_or_accepts_stale_sources(self):
        pin = dict(netbox_id=1, camera_sites=["lab"], camera_type_id=2, camera_role_id=3)
        entries = {"recorders": {"west": pin}}
        with patch.dict(os.environ, {}, clear=True), patch.object(axis, "read_nvr") as nvr:
            self.assertTrue(camera_sync.preflight(None, [], entries, "west")["blocked"])
            nvr.assert_not_called()
        with (
            patch.dict(os.environ, UPDATER_DSN="test"),
            patch.object(recorders, "verify", return_value={"conflicts": []}),
            patch.object(updater, "read", return_value={"west": {"status": "Cached"}}),
            patch.object(camera_sync, "_sites", return_value={"lab": 1}),
            patch("netops.netbox.NetBox") as client,
        ):
            client.api.return_value = {"custom_fields": dict.fromkeys(camera_sync.FIELDS)}
            check = camera_sync.preflight(client, [], entries, "west")
            self.assertTrue(check["blocked"])
            self.assertIn("expired", check["reason"])
            self.assertEqual({c.args[0] for c in client.api.call_args_list}, {"GET"})

    def test_identity_or_location_conflict_keeps_last_trusted_attachment(self):
        pin = dict(netbox_id=7, camera_role_id=4, camera_type_id=5)
        sites = {"lab": 1}
        last = dict(device="leaf", site="lab", port="E1", vlan=2, seen="2026-01-01T00:00:00+00:00")
        row = dict(
            external_id="c1",
            name="west.Gate",
            serial="A",
            address="192.0.2.1",
            match="Reviewed",
            mac="02:00:00:00:00:01",
            issues=[],
            last=last,
        )
        create = camera_sync.changes([row], {}, pin, sites)["create"][0]
        existing = {"c1": dict(create, site={"id": 1}, role={"id": 4}, id=14)}
        for override in ({"mac": "02:00:00:00:00:02"}, {"issues": ["inventory serial mismatch"]}):
            with self.assertRaises(Hold):
                camera_sync.changes([row | override], existing, pin, sites)
        for override, expected in [
            ({"mac": None, "last": None}, "unmapped"),
            ({"last": dict(last, site="other")}, "review"),
            ({"last": dict(last, port="E2")}, "review"),
            ({"last": dict(last, port="E2", active=False, seen="2026-01-02T00:00:00+00:00")}, "stale"),
            ({"last": dict(last, seen="2025-12-31T00:00:00+00:00")}, "review"),
        ]:
            with self.subTest(override=override):
                plan = camera_sync.changes([row | override], existing, pin, sites)
                fields = plan["update"][0]["custom_fields"]
                self.assertEqual(fields["cam_state"], expected)
                self.assertFalse(fields.keys() & {"cam_port", "cam_switch", "cam_seen", "cam_mac"})
                self.assertEqual(plan["states"], {expected: 1})

    def test_fleet_delta(self):
        pin = {"netbox_id": 7, "camera_role_id": 4, "camera_type_id": 5}
        rows = [
            {
                "name": f"west.Dock-{i}",
                "external_id": str(i),
                "serial": f"LAB{i}",
                "mac": None,
                "address": None,
                "match": None,
                "issues": ["no verified MAC mapping"],
                "last": None,
            }
            for i in range(10000)
        ]
        create = camera_sync.changes(rows, {}, pin, {"lab": 1})["create"]
        current = {
            d["custom_fields"]["cam_external_id"]: dict(d, id=i, site={"id": 1}, role={"id": 4})
            for i, d in enumerate(create, 1)
        }
        rows[87]["name"] = "west.New"
        result = camera_sync.changes(rows, current, pin, {"lab": 1})
        self.assertEqual(result["create"], [])
        self.assertEqual(
            result["update"],
            [
                {
                    "id": current["87"]["id"],
                    "name": "west.New",
                    "custom_fields": {"cam_display": "west.New"},
                }
            ],
        )

    @patch.dict(os.environ, {"UPDATER_DSN": "configured"}, clear=True)
    def test_external_mode_never_falls_back_to_live_polling(self):
        with (
            patch.object(updater, "read", side_effect=OSError("offline")),
            patch.object(axis, "read_nvr") as nvr,
        ):
            with self.assertRaises(OSError):
                cameras.sources({"recorders": {"west": {"address": "192.0.2.1"}}})
            nvr.assert_not_called()
