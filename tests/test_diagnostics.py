import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from netops import Refused, diagnostics
from netops.change import digest
from netops_inventory import connectivity, netdisco, registry
from netops_inventory.model import inventory, load
from tools import credentials


class Diagnostics(unittest.TestCase):
    def test_diagnostic_profile_rejects_unsafe_links_and_unscoped_readers(self):
        cfg = load(Path("examples/diagnostics.yml"))
        self.assertEqual(diagnostics.profile(cfg)["readers"], {})
        for bad in [
            {"readers": {"ops": []}},
            {"readers": {"ops": ["*"]}},
            {"recorder": cfg["camera"]},
            {"netdisco": "http://untrusted"},
            {"netdisco": "https://user:pw@nd.example.org"},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                diagnostics.profile(cfg | bad)

    def test_a_plan_that_stops_half_way_says_what_was_written(self):
        actions = [
            {"method": "POST", "path": "extras/saved-filters", "body": {"name": name}}
            for name in ("Cameras", "Recorders", "Switches")
        ]
        document, api = {"actions": actions}, Mock()
        api.api.side_effect = [{}, RuntimeError("HTTP 502"), {}]
        with self.assertRaisesRegex(Refused, r"stopped at Recorders .*before it: Cameras\. .*new plan"):
            diagnostics.apply(api, document, digest(document))
        self.assertEqual(api.api.call_count, 2)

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

    def test_http_requires_current_approved_mapping(self):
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

    def test_http_job_has_the_inventory_it_compares_with_and_no_other_login(self):
        logins = credentials.load()
        grant = credentials.job_grant(logins, "camera_http", plan=False, approved=False)
        self.assertEqual(grant, {"paths": ["updater/read"], "optional": []})
        given = {name: "set" for path in grant["paths"] for name in logins["paths"][path]}
        now = {"status": "Available", "checked": datetime.now(UTC).isoformat()}
        now["items"] = [{"address": "10.1.2.3", "external_id": "c1"}]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("netops_inventory.updater.read", return_value={"west": now}),
            patch.object(connectivity, "check_http") as check,
        ):
            path = Path(tmp) / "cameras.yml"
            path.write_text(
                "recorders: {west: {address: 192.0.2.10}}\ncameras: {dock: {recorder: west, external_id: c1, http_check_ip: 10.1.2.3}}\n"
            )
            with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
                connectivity.diagnostic([], path, "dock")
            check.assert_not_called()
            with patch.dict(os.environ, given, clear=True):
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
