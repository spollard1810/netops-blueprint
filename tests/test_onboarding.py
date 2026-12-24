import os
import unittest
from pathlib import Path
from unittest.mock import patch

from netops_inventory import cameras, registry, setup
from netops_inventory.model import load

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
            patch("netops_inventory.axis.request") as request,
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

    def test_duplicate_recorder_binding(self):
        entries = load(REGISTRY)
        entries["cameras"]["cam-02"]["external_id"] = "c01"
        with self.assertRaises(ValueError):
            registry.bindings(entries)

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
