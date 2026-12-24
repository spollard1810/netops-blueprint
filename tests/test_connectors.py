import ast
import json
import tempfile
import unittest
from pathlib import Path

from connectors.__main__ import check
from netops_inventory import mapping

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted(path.parent for path in (ROOT / "connectors").glob("*/connector.py"))
# Older code that still speaks SolarWinds itself. Remove entries as they move; never add one.
FIELD_NAMES_ALLOWED = {
    "apps/automation/netops/solarwinds.py",
    "packages/inventory/netops_inventory/source.py",
}


# Field names no API owns: finding them elsewhere proves nothing.
EVERYDAY_WORDS = {"status", "hostname"}


def imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


class Boundaries(unittest.TestCase):
    def test_every_source_folder_is_complete(self):
        self.assertTrue(SOURCES)
        for folder in SOURCES:
            for name in ("mapping.yml", "sample.json", "README.md", "__init__.py"):
                self.assertTrue((folder / name).exists(), f"{folder.name} lacks {name}")

    def test_no_connector_uses_another(self):
        for folder in SOURCES:
            for path in folder.rglob("*.py"):
                others = [
                    n
                    for n in imports(path)
                    if n.startswith("connectors.") and n.split(".")[1] != folder.name
                ]
                self.assertEqual(others, [], path)

    def test_shared_package_knows_no_connector(self):
        for path in (ROOT / "packages").rglob("*.py"):
            self.assertEqual([n for n in imports(path) if n.split(".")[0] == "connectors"], [], path)

    def test_field_names_stay_in_their_folder(self):
        files = [
            p
            for top in ("apps", "packages", "deploy/compose/netbox")
            for p in (ROOT / top).rglob("*.py")
        ]
        for folder in SOURCES:
            names = {
                s
                for s in mapping.read(folder / "mapping.yml", folder.name, "none").sources()
                if "." not in s and s not in EVERYDAY_WORDS
            }
            for path in files:
                if path.relative_to(ROOT).as_posix() in FIELD_NAMES_ALLOWED:
                    continue
                strings = {
                    node.value
                    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                }
                self.assertEqual(names & strings, set(), f"{path} uses {folder.name} field names")


class Check(unittest.TestCase):
    def test_report_shows_source_next_to_ours(self):
        with tempfile.TemporaryDirectory() as folder:
            onboarding = Path(folder, "onboarding.yml")
            onboarding.write_text("management_networks: [192.0.2.0/29]", encoding="utf-8")
            report = check("solarwinds", sample=True, rows=1, onboarding=onboarding)
        example = report["examples"][0]
        self.assertEqual(
            (example["source"]["Caption"], example["ours"]["name"]), ("access-01", "access-01")
        )
        self.assertIn("site", report["never_filled"])
        self.assertEqual(report["held_back"]["access-02"], ["address outside management_networks"])
        self.assertNotIn("access-01", report["held_back"])
        json.dumps(report)


if __name__ == "__main__":
    unittest.main()
