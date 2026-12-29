import ast
import json
import os
import re
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

import requests
import yaml

from connectors.__main__ import check
from connectors.clearpass import connector as clearpass
from lab.https import server
from netops_inventory import mapping, source

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted(path.parent for path in (ROOT / "connectors").glob("*/connector.py"))
# Older code that still speaks SolarWinds itself. Remove entries as they move; never add one.
FIELD_NAMES_ALLOWED = {
    "apps/automation/netops/solarwinds.py",
    "packages/inventory/netops_inventory/source.py",
}


# Field names no API owns: finding them elsewhere proves nothing. `device.name` is also one of ours (canonical.schema.json).
EVERYDAY_WORDS = {"status", "hostname", "device.name"}


def strings(path):
    """Every text in the file's code."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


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
            names = set(mapping.read(folder / "mapping.yml", folder.name, "none").sources())
            for path in files:
                if path.relative_to(ROOT).as_posix() in FIELD_NAMES_ALLOWED:
                    continue
                used = (names - EVERYDAY_WORDS) & set(strings(path))
                self.assertEqual(used, set(), f"{path} uses {folder.name} field names")

    def test_only_its_connector_reads_netdiscos_tables(self):
        # Its field names are parts of SQL, so the test above cannot see them. The setup asks through psql in the database's
        # own container and is not meant here.
        table = re.compile(r"\b(?:from|join)\s+(?:node|device)(?:_\w+)?\b", re.I)
        connector = ROOT / "connectors/netdisco/connector.py"
        self.assertTrue(any("SELECT" in text and table.search(text) for text in strings(connector)))
        for top in ("apps", "packages", "deploy/compose/netbox", "connectors"):
            for path in (ROOT / top).rglob("*.py"):
                if path != connector:
                    found = [text for text in strings(path) if "SELECT" in text and table.search(text)]
                    self.assertEqual(found, [], path)


class Requests(unittest.TestCase):
    """The HTTPS call every connector uses, against a server that says "too many requests"."""

    def setUp(self):
        asked = self.asked = []
        self.answers = []

        class Handler(BaseHTTPRequestHandler):
            def answer(handler):
                asked.append(handler.command)
                status, wait = self.answers.pop(0)
                handler.send_response(status)
                if wait:
                    handler.send_header("Retry-After", wait)
                handler.send_header("Content-Length", "2")
                handler.end_headers()
                handler.wfile.write(b"[]")

            def do_PUT(handler):
                # It arrived, and then the connection breaks: a damaged TLS record in place of the answer.
                asked.append("PUT")
                os.write(handler.connection.fileno(), bytes.fromhex("1703030020") + b"x" * 32)

            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        running = server(Handler)
        self.url, certificate = running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)
        for patcher in (
            patch.dict(os.environ, REQUESTS_CA_BUNDLE=certificate),
            patch("urllib3.util.retry.time.sleep", self.slept),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def slept(self, seconds):
        self.asked.append(seconds)

    def test_it_waits_as_long_as_it_was_asked_to(self):
        self.answers = [(429, "7"), (429, "3600"), (200, None)]
        self.assertEqual(source.request("GET", self.url).json(), [])
        self.assertEqual(self.asked, ["GET", 7, "GET", 60, "GET"])

    def test_a_write_is_never_sent_twice(self):
        with self.assertRaises(requests.exceptions.SSLError):
            source.request("PUT", self.url)
        self.assertEqual(self.asked, ["PUT"])

    def test_other_refusals_are_not_repeated(self):
        for method, answers in (
            ("GET", [(429, None)]),
            ("GET", [(500, "7")]),
            ("POST", [(429, "7")]),
            ("GET", [(429, "7"), (429, "7"), (429, "7")]),
        ):
            with self.subTest(method=method, answers=answers):
                self.asked.clear()
                self.answers = list(answers)
                with self.assertRaises(source.Refusal) as refused:
                    source.request(method, self.url)
                self.assertEqual(refused.exception.status, answers[0][0])
                self.assertEqual(self.asked.count(method), len(answers))


class Overrides(unittest.TestCase):
    def test_a_mapping_names_the_file_with_our_own_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(clearpass.load_mapping(folder).local)
            own = Path(folder, "clearpass.yml")
            own.write_text("values: {category: {Turnstile: Camera}}\n", encoding="utf-8")
            fields = clearpass.load_mapping(folder)
        self.assertEqual(fields.local, own)
        self.assertEqual(fields.get("category", {"Endpoint.Device-Category": "turnstile"}), "Camera")

    def test_every_service_that_reads_a_source_is_told_where_they_are(self):
        """The reviewed settings are mounted there; the default path only fits a job in the repository's root."""
        compose = yaml.safe_load(
            (ROOT / "deploy/compose/services/netbox.yaml").read_text(encoding="utf-8")
        )
        oxidized = yaml.safe_load(
            (ROOT / "deploy/compose/services/oxidized.yaml").read_text(encoding="utf-8")
        )
        script = (ROOT / "deploy/compose/oxidized/cloudvision-read.sh").read_text(encoding="utf-8")
        told = {
            name: compose["services"][name]["environment"].get("NETOPS_MAPPINGS")
            for name in ("worker", "scripts")
        }
        told["oxidized"] = re.search(r"^export NETOPS_MAPPINGS=(\S+)$", script, re.M)[1]
        for name, path in told.items():
            services = compose["services"] | oxidized["services"]
            mounts = {
                mount["target"]
                for mount in services[name]["volumes"]
                if isinstance(mount, dict) and mount["source"] == "../../inventory"
            }
            self.assertIn(str(path).removesuffix("/mappings"), mounts, name)

    def test_a_job_judges_a_reading_of_netdisco_as_the_worker_does(self):
        services = ROOT / "deploy/compose/services"
        worker, runner = (
            yaml.safe_load((services / file).read_text(encoding="utf-8"))["services"][name][
                "environment"
            ]
            for file, name in (("netbox.yaml", "worker"), ("runner.yaml", "runner"))
        )
        code = (ROOT / "connectors/netdisco/connector.py").read_text(encoding="utf-8")
        used = set(re.findall(r'"(NETDISCO_[A-Z_]+)"', code)) - {"NETDISCO_DSN"}
        self.assertTrue(used)
        self.assertEqual(
            {name: runner.get(name) for name in used}, {name: worker[name] for name in used}
        )
        # Semaphore hands a job only the variables this list names.
        self.assertEqual(used - set(json.loads(runner["SEMAPHORE_FORWARDED_ENV_VARS"])), set())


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
