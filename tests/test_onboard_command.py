import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from connectors.solarwinds import connector
from netops import cli
from netops_inventory.source import Refusal


class Messages(unittest.TestCase):
    """A person without the source code must learn from the message what to correct."""

    def run_command(self, *args, settings="management_networks: [192.0.2.0/24]", source="solarwinds"):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "onboarding.yml")
            if settings is not None:
                path.write_text(settings, encoding="utf-8")
            argv = ["netops", "--inventory", "examples/inventory.yml", "onboard", source]
            output = io.StringIO()
            with (
                patch("sys.argv", [*argv, "--settings", str(path), *args]),
                contextlib.redirect_stderr(output),
            ):
                return cli.main(), output.getvalue()

    def test_short_live_import_stops_before_netbox(self):
        with (
            patch("connectors.solarwinds.connector.read", return_value=([{}] * 180, [])),
            patch("netops.commands.onboarding.NetBox") as api,
        ):
            code, text = self.run_command(
                "--apply",
                settings="management_networks: [192.0.2.0/24]\nimport_bounds: {solarwinds: [1900, 2100]}",
            )
        self.assertEqual(code, 1)
        self.assertIn("quarantined", text)
        api.assert_not_called()

    def test_only_a_report_works_without_reviewed_bounds(self):
        sample = Path(connector.__file__).with_name("sample.json")
        rows = json.loads(sample.read_text(encoding="utf-8"))
        with (
            patch("connectors.solarwinds.connector.read", return_value=(rows, [])),
            patch("netops.commands.onboarding.NetBox") as api,
            patch("netops.commands.onboarding.Import") as importer,
        ):
            code, text = self.run_command("--apply")
            self.assertEqual(code, 1)
            self.assertIn("no import_bounds", text)
            api.assert_not_called()
            importer.return_value.run.return_value = {}
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.run_command()[0], 0)

    def test_missing_settings_file(self):
        code, text = self.run_command("--sample", settings=None)
        self.assertEqual(code, 1)
        self.assertIn("copy examples/onboarding.yml", text)

    def test_open_network_is_named(self):
        code, text = self.run_command("--sample", settings="management_networks: [0.0.0.0/0]")
        self.assertEqual(code, 1)
        self.assertIn("must list specific networks", text)

    def test_what_was_written_is_said_also_when_the_details_fail(self):
        with (
            patch("connectors.ion.connector.read", return_value=([], [])),
            patch(
                "connectors.ion.connector.details", side_effect=TypeError("an answer nobody expected")
            ),
            patch("netops.commands.onboarding.NetBox"),
            patch("netops.commands.onboarding.Import") as importer,
            contextlib.redirect_stdout(io.StringIO()) as printed,
        ):
            importer.return_value.run.return_value = {"created": {"devices": 2}}
            importer.return_value.report = {"held_back": []}
            code, text = self.run_command(source="ion")
        self.assertEqual((code, json.loads(printed.getvalue())["created"]), (1, {"devices": 2}))
        self.assertIn("TypeError", text)

    def test_a_page_or_a_refusal_instead_of_data_is_named(self):
        for answer, said in (
            (requests.JSONDecodeError("Expecting value", "<html>", 0), "something else than data"),
            (Refusal(502), "HTTP 502"),
        ):
            with (
                self.subTest(said=said),
                patch("connectors.solarwinds.connector.read", side_effect=answer),
                patch("netops.commands.onboarding.NetBox") as api,
            ):
                code, text = self.run_command("--apply")
                self.assertEqual(code, 1)
                self.assertIn(said, text)
                api.assert_not_called()

    def test_made_up_data_is_never_written(self):
        code, text = self.run_command("--sample", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("made-up data is never written", text)


if __name__ == "__main__":
    unittest.main()
