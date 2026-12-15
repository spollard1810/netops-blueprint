import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from netops import cameras, frigate, setup, tracker
from netops.model import load

REGISTRY = Path("examples/cameras.yml")


class Onboarding(unittest.TestCase):
    def test_frigate_export_is_opt_in_and_secret_free(self):
        registry = load(REGISTRY)
        with patch.dict(os.environ, FRIGATE_LAB_ONE="private-url"):
            config = frigate.config(registry)
        self.assertEqual(set(config["camera_groups"]), {"nvr-01", "nvr-02"})
        self.assertEqual(config["cameras"]["cam_020000000101"]["friendly_name"], "nvr-02.Reception")
        self.assertNotIn("private-url", json.dumps(config))
        self.assertNotIn("cam_020000000002", config["cameras"])
        self.assertFalse(config["cameras"]["cam_020000000001"]["record"]["enabled"])
        for value in ["rtsp://example.invalid", "FRIGATE_LAB_TWO"]:
            registry["cameras"]["cam-01"]["frigate_stream_env"] = value
            with self.assertRaises(ValueError):
                frigate.config(registry)

    def test_named_nvr_and_duplicate_identity(self):
        entries = setup.enroll(REGISTRY, "north", "198.51.100.15", "LAB-15")
        entries["cameras"]["cam-03"] = {
            "camera_name": "FrontDoor",
            "mac": "020000000003",
            "port": 1,
            "recorder": "north",
        }
        self.assertEqual(cameras.registered(entries)[-1][0], "north.FrontDoor")
        for name, address, serial in [
            ("nvr_01", "198.51.100.15", "new"),
            ("new", "198.51.100.10", "new"),
            ("new", "198.51.100.15", "LAB-NVR-01"),
        ]:
            with self.assertRaises(ValueError):
                setup.enroll(REGISTRY, name, address, serial)

    def test_pull_only_returns_inventory_fields(self):
        with (
            patch("netops.cameras._verified_nvr", return_value=("https://example.invalid/", None, {})),
            patch("netops.cameras.request") as request,
        ):
            request.return_value.content = b"<DeviceResponse><ListDevicesSuccess><Device><Id>c01</Id><Description>Dock</Description><Port>554</Port><Username>sample</Username><Serialnumber>SN01</Serialnumber><Address>198.51.100.1</Address></Device></ListDevicesSuccess></DeviceResponse>"
            self.assertEqual(
                cameras.pull(REGISTRY, "nvr-01"),
                [
                    {
                        "name": "nvr-01.Dock",
                        "external_id": "c01",
                        "serial": "SN01",
                        "address": "198.51.100.1",
                    }
                ],
            )
            request.return_value.content = b"<DeviceResponse><GeneralError/></DeviceResponse>"
            with self.assertRaises(ValueError):
                cameras.pull(REGISTRY, "nvr-01")

    @patch.dict(
        os.environ, {"TRACKER_DEMO": "1", "AXIS_NVR_01_PASSWORD": "never-return-this"}, clear=True
    )
    def test_filter_sort_and_setup(self):
        with TestClient(tracker.create_app()) as client:
            info = client.get("/api/setup")
            self.assertNotIn("never-return-this", info.text)
            self.assertEqual(info.json()["devices"], 11)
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
            self.assertEqual(nvrs[2]["status"], "Unavailable")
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

    def test_duplicate_camera_names(self):
        entries = load(REGISTRY)
        entries["cameras"]["cam-02"]["camera_name"] = "Cam-01"
        with self.assertRaises(ValueError):
            cameras.registered(entries)
