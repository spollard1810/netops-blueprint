import os
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from netops_inventory import netdisco
from netops_inventory.model import inventory, load
from netops_tracker import connectivity, tracker
from tools.migration.plan import plan


class Locator(unittest.TestCase):
    @patch.dict(os.environ, {"TRACKER_DEMO": "1"}, clear=True)
    def test_paged_demo_and_no_http(self):
        with TestClient(tracker.create_app()) as client:
            page = client.get("/api/cameras?limit=1&offset=1").json()
            self.assertEqual(page["total"], 7)
            self.assertEqual(page["results"][0]["name"], "nvr-01.cam-02")
            self.assertEqual(client.get("/api/cameras?limit=101").status_code, 422)
            self.assertEqual(client.get("/api/cameras?state=unmapped").json()["total"], 2)
            row = client.get("/api/cameras?q=198.51.100.101").json()["results"][0]
            self.assertEqual(
                (row["last"]["device"], row["last"]["port"], row["poe"]["status"]),
                ("leaf-01", "Ethernet1", "deliveringPower"),
            )
            self.assertFalse(row["http_enabled"])
            self.assertEqual(
                client.post(
                    "/api/cameras/http?recorder=nvr-01&external_id=c01",
                    headers={"X-NetOps-Action": "test-http"},
                ).status_code,
                409,
            )

    def test_exact_switch_port_and_ambiguous_location(self):
        sample = load(Path("examples/observations.yml"))
        devices = inventory(Path("examples/inventory.yml"))
        row = {"last": {"switch": "192.0.2.9", "port": "Ethernet1"}, "issues": []}
        self.assertFalse(netdisco.port_power([row], devices, sample))
        row["last"]["port"] = "Ethernet3"
        readings = netdisco.port_power([row], devices, sample)
        self.assertEqual(readings["192.0.2.9", "Ethernet3"]["status"], "searching")
        row["issues"].append("multiple active locations")
        self.assertFalse(netdisco.port_power([row], devices, sample))

    def test_http_is_head_only_and_reports_answers(self):
        for code in (200, 301, 401, 403, 405):
            with patch("netops_tracker.connectivity.HTTPConnection") as conn:
                session = conn.return_value
                session.getresponse.return_value.__enter__.return_value.status = code
                result = connectivity.check_http("10.0.0.3")
                self.assertEqual((result["outcome"], result["status"]), ("responded", code))
                session.request.assert_called_once_with("HEAD", "/", headers={"Connection": "close"})
        for error, reason in [
            (TimeoutError, "timeout"),
            (ConnectionRefusedError, "refused"),
            (OSError, "no_response"),
        ]:
            with patch("netops_tracker.connectivity.HTTPConnection") as conn:
                conn.return_value.request.side_effect = error
                self.assertEqual(connectivity.check_http("10.0.0.3")["outcome"], reason)

    def test_reviewed_target_expires_and_cannot_move(self):
        key = ("nvr", "id")
        ip = "10.1.1.5"
        checks = connectivity.approved_checks({key: {"http_check_ip": ip, "serial": "SN"}}, set())
        for rejected in ("127.0.0.1", "169.254.1.1", "::1", "10.1.1.6"):
            with self.assertRaises(ValueError):
                connectivity.approved_checks({key: {"http_check_ip": rejected}}, {"10.1.1.6"})
        item = {"external_id": "id", "address": ip, "serial": "SN"}
        now = datetime.now(UTC)
        source = {"status": "Available", "checked": now.isoformat(), "items": [item]}
        self.assertEqual(connectivity.available_checks(checks, {"nvr": source}), {key: ip})
        for change in (
            {"items": [dict(item, address="10.1.1.6")]},
            {"items": [dict(item, serial="new")]},
            {"status": "Cached"},
            {"checked": (now - timedelta(hours=1)).isoformat()},
        ):
            self.assertFalse(connectivity.available_checks(checks, {"nvr": source | change}))

    def test_job_mapping_preserves_unrelated_templates(self):
        catalog = load(Path("automation/catalog.yml"))
        existing = load(Path("examples/job-templates.json"))
        result = plan(catalog, existing, {"sync": [20], "diode": [14]})
        self.assertEqual(result["preserve_unmapped_ids"], [97])
        self.assertTrue(result["review_netbox_ownership"])
        with self.assertRaises(ValueError):
            plan(catalog, existing, {"backup": [999]})
        with self.assertRaises(ValueError):
            plan(catalog, {"results": existing, "next": "page2", "count": 15}, {})
