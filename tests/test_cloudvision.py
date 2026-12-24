import contextlib
import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import yaml

from connectors.cloudvision import connector
from lab.cloudvision import TOKEN, Tenant, simulator
from netops import cli, oxidized
from netops_inventory import onboard
from netops_inventory.model import Facts, inventory

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/inventory.yml"
CONFIG = "! device: leaf-01 (DCS-7050SX3-48YC8, EOS-4.32.2F)\n!\nhostname leaf-01\n!\nend\n"


class CloudVision(unittest.TestCase):
    def setUp(self):
        self.tenant = Tenant(configurations={"02:00:00:00:00:01": CONFIG})
        running = simulator(self.tenant)
        url, certificate = running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        login = {
            "CLOUDVISION_URL": url,
            "CLOUDVISION_TOKEN": TOKEN,
            "REQUESTS_CA_BUNDLE": str(certificate),
        }
        environment = patch.dict(os.environ, login)
        environment.start()
        self.addCleanup(environment.stop)
        self.fields = connector.load_mapping("none")

    def configuration(self, name="leaf-01"):
        return connector.configuration(name, self.fields)

    def test_the_configuration_comes_with_the_identity(self):
        device, text = self.configuration()
        self.assertEqual(text, CONFIG)
        self.assertEqual(
            (device["model"], device["serial"], device["version"]),
            ("DCS-7050SX3-48YC8", "SSJ00000001", "4.32.2F"),
        )

    def test_only_one_switch_that_reports_now_counts(self):
        with self.assertRaisesRegex(ValueError, "does not report"):
            self.configuration("leaf-02")
        with self.assertRaisesRegex(ValueError, "has no device called leaf-03"):
            self.configuration("leaf-03")
        self.tenant.devices.append(self.tenant.devices[0] | {"key": {"deviceId": "SSJ00000009"}})
        with self.assertRaisesRegex(ValueError, "2 devices called leaf-01"):
            self.configuration()
        self.tenant.devices[-1]["streamingStatus"] = "STREAMING_STATUS_INACTIVE"  # the unit it replaced
        self.assertEqual(self.configuration()[0]["serial"], "SSJ00000001")

    def test_refusals_say_why_and_nothing_else(self):
        self.tenant.configurations.clear()
        with self.assertRaisesRegex(ValueError, "no running configuration") as caught:
            self.configuration()
        self.assertNotIn("canary", str(caught.exception))
        self.tenant.broken = True
        with self.assertRaisesRegex(ValueError, "stopped in the middle"):
            self.configuration()
        self.tenant.token = "another"
        with self.assertRaisesRegex(ValueError, "refused the token"):
            self.configuration()

    def test_command_output_is_what_the_archive_reads(self):
        with tempfile.TemporaryDirectory() as folder:
            rows = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
            row = next(row for row in rows if row["platform"] == "eos") | {"name": "leaf-01"}
            path = Path(folder, "devices.yml")
            path.write_text(yaml.safe_dump([row]), encoding="utf-8")
            out = io.StringIO()
            args = ["netops", "--inventory", str(path), "cloudvision-config", "leaf-01"]
            with (
                patch("sys.argv", args),
                patch.dict(os.environ, NETOPS_MAPPINGS="none"),
                contextlib.redirect_stdout(out),
            ):
                self.assertEqual(cli.main() or 0, 0)
            header, body = oxidized.split(out.getvalue())
        self.assertEqual(body, CONFIG)
        self.assertEqual(
            oxidized.parse("eos", header, body), Facts("DCS-7050SX3-48YC8", "SSJ00000001", "4.32.2F")
        )


class Choice(unittest.TestCase):
    def chosen(self, line):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "onboarding.yml")
            path.write_text(f"management_networks: [192.0.2.0/24]\n{line}\n", encoding="utf-8")
            return onboard.read_from_cloudvision(path)

    def test_by_everything_site_or_switch(self):
        for line, expected in (
            ("", (False, False)),
            ("read_from_cloudvision: false", (False, False)),
            ("read_from_cloudvision: true", (True, True)),
            ("read_from_cloudvision: [Harbor East]", (True, False)),
            ("read_from_cloudvision: [LEAF-02]", (False, True)),
        ):
            with self.subTest(line):
                test = self.chosen(line)
                self.assertEqual((test("leaf-01", "harbor-east"), test("leaf-02", "depot")), expected)
        self.assertFalse(onboard.read_from_cloudvision("missing.yml")("leaf-01", "harbor"))
        for wrong in ("leaf-01", "[]", "[7]", "['']", "{leaf-01: 2026-01-31}"):
            with (
                self.subTest(wrong),
                self.assertRaisesRegex(ValueError, "read_from_cloudvision is true"),
            ):
                self.chosen(f"read_from_cloudvision: {wrong}")

    def test_a_mistyped_host_key_rule_stops_instead_of_recording(self):
        self.assertFalse(self.chosen("new_host_keys: refuse")("leaf-01", "harbor"))
        for wrong in ("Refuse", "no", "refused"):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, "must be record or refuse"):
                self.chosen(f"new_host_keys: {wrong}")

    def test_only_arista_switches_change_how_they_are_read(self):
        devices = inventory(EXAMPLE)
        ssh = oxidized.targets(devices)
        through = oxidized.targets(devices, lambda name, site: True)
        self.assertNotIn("eoscloudvision", ssh)
        changed = [
            (old, new)
            for old, new in zip(ssh.splitlines(), through.splitlines(), strict=True)
            if old != new
        ]
        arista = [d.name for d in devices if d.platform == "eos"]
        self.assertEqual([old.split(",")[0] for old, _ in changed], arista)
        for old, new in changed:
            self.assertEqual(new, old.replace(",eos,", ",eoscloudvision,"))

    def test_reading_through_cloudvision_allows_no_push(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "onboarding.yml")
            path.write_text(
                "management_networks: [192.0.2.0/24]\nread_from_cloudvision: true\n", encoding="utf-8"
            )
            self.assertFalse(onboard.cloudvision_exception(path, "leaf-01", date(2026, 1, 1)))


if __name__ == "__main__":
    unittest.main()
