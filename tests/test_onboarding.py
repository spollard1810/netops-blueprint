import os
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from netops_inventory import cameras, onboard, registry, setup
from netops_inventory.model import load
from tools.setup import steps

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


class Pages(unittest.TestCase):
    """What the pages tell somebody to decide, to allow or to open is what the onboarding has."""

    START = Path("docs/start.md").read_text(encoding="utf-8")

    def test_every_line_of_the_settings_is_a_decision_with_a_place(self):
        example = Path("examples/onboarding.yml").read_text(encoding="utf-8")
        page = Path("docs/decide.md").read_text(encoding="utf-8")
        line = re.compile(r"^(?:# )?([a-z]+(?:_[a-z]+)+): ", re.M)
        names = line.findall(example)
        self.assertGreaterEqual(len(names), 10)
        self.assertEqual([name for name in names if f"`{name}" not in page], [])
        # The lines that are only shown there can be used as they are.
        with TemporaryDirectory() as folder:
            file = Path(folder) / "onboarding.yml"
            file.write_text(line.sub(r"\1: ", example), encoding="utf-8")
            self.assertEqual(onboard.port_actions(file, "access-01"), ["bounce", "poe", "cable"])

    def test_who_limits_the_read_only_login_gets_the_commands_that_are_run(self):
        names = {"ios": "Catalyst", "nxos": "Nexus", "eos": "Arista"}
        table = {}
        for name in names.values():
            row = re.search(rf"^\| {name} \|.+", self.START, re.M)[0]
            table[name] = tuple(
                tuple(re.findall(r"`([^`]+)`", cell.replace(r"\|", "|").replace("PORT", "{}")))
                for cell in re.split(r"(?<!\\)\|", row)[2:4]
            )
        self.assertEqual(table, {names[platform]: columns for platform, columns in steps.READS.items()})

    def test_the_screens_have_the_numbers_the_pages_give_them(self):
        numbers = {step.id: number for number, step in enumerate(steps.STEPS, 1)}
        titles = [step.title for step in steps.STEPS]
        rows = re.findall(r"^\| (\d+)\. (.+?) \|", self.START, re.M)
        self.assertEqual([int(number) for number, _ in rows], list(numbers.values()))
        for (_, name), title in zip(rows, titles, strict=True):
            self.assertTrue(title.startswith(name), (name, title))
        server = Path("docs/server.md").read_text(encoding="utf-8")
        for step, row in (
            ("solarwinds", "SolarWinds"),
            ("logins", "Switches: SNMP and read-only SSH"),
            ("ion", "Palo Alto SD-WAN"),
            ("cloudvision", "CloudVision"),
            ("meraki", "Meraki"),
        ):
            self.assertIn(f"\n| {row} | `sh setup.sh onboard`, step {numbers[step]}", server)
        self.assertIn(f"the backup password** shown in step {numbers['safety']} ", server)
