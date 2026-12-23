import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from netops import cli


class Messages(unittest.TestCase):
    """A person without the source code must learn from the message what to correct."""

    def run_command(self, *args, settings="management_networks: [192.0.2.0/24]"):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "onboarding.yml")
            if settings is not None:
                path.write_text(settings, encoding="utf-8")
            argv = ["netops", "--inventory", "examples/inventory.yml", "onboard", "solarwinds"]
            output = io.StringIO()
            with (
                patch("sys.argv", [*argv, "--settings", str(path), *args]),
                contextlib.redirect_stderr(output),
            ):
                return cli.main(), output.getvalue()

    def test_missing_settings_file(self):
        code, text = self.run_command("--sample", settings=None)
        self.assertEqual(code, 1)
        self.assertIn("copy examples/onboarding.yml", text)

    def test_open_network_is_named(self):
        code, text = self.run_command("--sample", settings="management_networks: [0.0.0.0/0]")
        self.assertEqual(code, 1)
        self.assertIn("must list specific networks", text)

    def test_made_up_data_is_never_written(self):
        code, text = self.run_command("--sample", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("made-up data is never written", text)


if __name__ == "__main__":
    unittest.main()
