import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from netops_inventory import cameras, setup
from netops_inventory.model import load
from netops_tracker import tracker

REGISTRY = Path("examples/cameras.yml")


class Onboarding(unittest.TestCase):
    def test_named_nvr_and_duplicate_identity(self):
        entries = setup.enroll(REGISTRY, "north", "198.51.100.15", None)
        self.assertEqual(entries["recorders"]["north"], {"address": "198.51.100.15"})
        for name, address, serial in [
            ("nvr_01", "198.51.100.15", "new"),
            ("new", "198.51.100.10", "new"),
            ("new", "198.51.100.15", "LAB-NVR-01"),
        ]:
            with self.assertRaises(ValueError):
                setup.enroll(REGISTRY, name, address, serial)

    def test_pull_only_returns_inventory_fields(self):
        with (
            patch.dict(os.environ, AXIS_NVR_02_USER="reader", AXIS_NVR_02_PASSWORD="fixture"),
            patch("netops_inventory.cameras.request") as request,
        ):
            request.return_value.content = b"<DeviceResponse><ListDevicesSuccess><Device><Id>c01</Id><Description>Dock</Description><Port>554</Port><Username>sample</Username><Serialnumber>SN01</Serialnumber><Address>198.51.100.1</Address></Device></ListDevicesSuccess></DeviceResponse>"
            self.assertEqual(
                cameras.pull(REGISTRY, "nvr-02"),
                [
                    {
                        "name": "nvr-02.Dock",
                        "external_id": "c01",
                        "serial": "SN01",
                        "address": "198.51.100.1",
                    }
                ],
            )
            self.assertEqual(request.call_count, 1)
            self.assertEqual(
                request.call_args.args,
                ("GET", "https://198.51.100.12/axis-cgi/externalipdeviceinfo/list.cgi"),
            )
            request.return_value.content = b"<DeviceResponse><GeneralError/></DeviceResponse>"
            with self.assertRaises(ValueError):
                cameras.pull(REGISTRY, "nvr-02")

    @patch.dict(
        os.environ, {"TRACKER_DEMO": "1", "AXIS_NVR_01_PASSWORD": "never-return-this"}, clear=True
    )
    def test_filter_sort_and_setup(self):
        with TestClient(tracker.create_app()) as client:
            info = client.get("/api/setup")
            self.assertNotIn("never-return-this", info.text)
            self.assertEqual(info.json()["devices"], 13)
            nvrs = client.get("/api/recorders").json()["results"]
            self.assertEqual(
                (nvrs[0]["name"], nvrs[0]["cameras"], nvrs[0]["status"]), ("nvr-01", 2, "Available")
            )
            for query in ("NVR-01.cam-02", "0200.0000.0002"):
                rows = client.get("/api/cameras", params={"q": query}).json()["results"]
                self.assertEqual([row["name"] for row in rows], ["nvr-01.cam-02"])
            rows = client.get("/api/cameras?sort=seen").json()["results"]
            self.assertEqual(rows[0]["last"]["device"], "leaf-01")
            self.assertEqual(
                client.get("/api/cameras?q=nvr-02.").json()["results"][0]["name"], "nvr-02.East lobby"
            )
            self.assertEqual(nvrs[2]["cameras"], 2)
            self.assertIsNone(client.get("/api/cameras?q=nvr-03.").json()["results"][0]["mac"])
            self.assertEqual(client.get("/api/cameras?sort=invalid").status_code, 422)
            self.assertEqual(client.get("/api/cameras?q=missing").json()["results"], [])
        types = setup.credential_types(REGISTRY)
        self.assertNotIn("never-return-this", json.dumps(types))
        for item in types:
            for field in item["inputs"]["fields"]:
                if field["id"].endswith(("password", "secret", "token", "dsn", "api_key")):
                    self.assertTrue(field["secret"])

    def test_private_files_reject_overwrite_and_multiline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "axis.env"
            setup.write_private(path, {"AXIS_A_PASSWORD": "a#$' b"}, False)
            with self.assertRaises(ValueError):
                setup.write_private(path, {"AXIS_A_PASSWORD": "different"}, False)
            with self.assertRaises(ValueError):
                setup.write_private(path, {"AXIS_A_PASSWORD": "line\nbreak"}, True)
            self.assertEqual(path.read_text(), "AXIS_A_PASSWORD=a#$' b\n")
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_okta_missing_signing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metadata.xml"
            path.write_text("<EntityDescriptor><IDPSSODescriptor/></EntityDescriptor>")
            with self.assertRaisesRegex(ValueError, "signing certificate"):
                setup.okta(path, "sso.example.org", "tracker.example.org")

    def test_duplicate_recorder_binding(self):
        entries = load(REGISTRY)
        entries["cameras"]["cam-02"]["external_id"] = "c01"
        with self.assertRaises(ValueError):
            cameras.bindings(entries)

    def test_inventory_does_not_require_a_camera_allowlist(self):
        entries = {"recorders": {"west": {"address": "198.51.100.10"}}}
        sample = {
            "recorders": {"west": [{"name": "west.Dock", "external_id": "1", "address": "192.0.2.99"}]},
            "bindings": [],
        }
        sources = cameras.read_recorders(entries, sample)
        for addresses, expected in [
            ([], None),
            (["020000000001"], "02:00:00:00:00:01"),
            (["020000000001", "020000000002"], None),
        ]:
            sample["bindings"] = [{"ip": "192.0.2.99", "mac": address} for address in addresses]
            row = cameras.inventory_rows(entries, sources, sample)[0]
            self.assertEqual((row["name"], row["mac"]), ("west.Dock", expected))
        self.assertIn("ambiguous IP mapping", row["issues"])
        sample["recorders"]["west"] = None
        cached = cameras.read_recorders(entries, sample, sources)
        self.assertEqual(cached["west"]["status"], "Cached")
        self.assertEqual(cached["west"]["items"], sources["west"]["items"])
        sample["recorders"]["west"] = []
        self.assertFalse(cameras.read_recorders(entries, sample, cached)["west"]["items"])
