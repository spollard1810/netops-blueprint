import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from netops import diagnostics
from netops_inventory import connectivity, netdisco, registry
from netops_inventory.model import inventory, load
from tools.migration.plan import plan


class Diagnostics(unittest.TestCase):
    def test_diagnostic_profile_rejects_unsafe_links_and_unscoped_readers(self):
        cfg = load(Path("inventory/diagnostics.yml"))
        for bad in [
            {"readers": {"ops": []}},
            {"readers": {"ops": ["*"]}},
            {"recorder": cfg["camera"]},
            {"netdisco": "http://untrusted"},
            {"awx": "https://awx.example.org"},
            {"netdisco": "https://user:pw@nd.example.org"},
            {"awx": "https://awx.example.org/launch", "http_template": 1},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                diagnostics.profile(cfg | bad)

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

    def test_awx_http_requires_current_approved_mapping(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("netops_inventory.cameras.sources") as feed,
            patch.object(connectivity, "check_http") as check,
        ):
            path = Path(tmp) / "cameras.yml"
            path.write_text(
                "recorders: {west: {address: 192.0.2.10}}\ncameras: {dock: {recorder: west, external_id: c1, http_check_ip: 10.1.2.3}}\n"
            )
            item = {"address": "10.1.2.4", "external_id": "c1"}
            feed.return_value = {
                "west": {
                    "status": "Available",
                    "checked": datetime.now(UTC).isoformat(),
                    "items": [item],
                }
            }
            with self.assertRaises(ValueError):
                connectivity.diagnostic([], path, "dock")
            check.assert_not_called()
            item["address"] = "10.1.2.3"
            connectivity.diagnostic([], path, "dock")
            check.assert_called_once_with("10.1.2.3")

    def test_http_is_head_only_and_reports_answers(self):
        for code in (200, 301, 401, 403, 405):
            with patch("netops_inventory.connectivity.HTTPConnection") as conn:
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
            with patch("netops_inventory.connectivity.HTTPConnection") as conn:
                conn.return_value.request.side_effect = error
                self.assertEqual(connectivity.check_http("10.0.0.3")["outcome"], reason)

    def test_reviewed_target_expires_and_cannot_move(self):
        key = ("nvr", "id")
        ip = "10.1.1.5"
        checks = registry.approved_checks({key: {"http_check_ip": ip, "serial": "SN"}}, set())
        for rejected in ("127.0.0.1", "169.254.1.1", "::1", "10.1.1.6"):
            with self.assertRaises(ValueError):
                registry.approved_checks({key: {"http_check_ip": rejected}}, {"10.1.1.6"})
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
