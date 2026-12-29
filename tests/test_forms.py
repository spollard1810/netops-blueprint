"""The forms in NetBox (deploy/compose/netbox/scripts/netops.py): who may use them, and which jobs they start."""

import ast
import re
import unittest
from pathlib import Path

import yaml

from tools.setup import services

ROOT = Path(__file__).resolve().parents[1]


def tree(path):
    return ast.parse((ROOT / path).read_text(encoding="utf-8")).body


def value(body, name):
    """What a module sets `name` to, without importing NetBox."""
    return next(
        ast.literal_eval(node.value)
        for node in body
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == name
    )


FORMS = tree("deploy/compose/netbox/scripts/netops.py")
NAMES = {
    node.name
    for node in FORMS
    if isinstance(node, ast.ClassDef) and [ast.unparse(base) for base in node.bases] == ["Script"]
}


class Forms(unittest.TestCase):
    def test_what_a_switch_answered_is_shown_as_plain_text(self):
        """NetBox makes links and pictures of what a form logs."""
        asks = [
            node.name
            for node in ast.walk(ast.Module(FORMS, []))
            if isinstance(node, ast.FunctionDef) and "semaphore.reason(" in ast.unparse(node)
        ]
        self.assertEqual(asks, ["_why"])

    def test_each_one_is_given_to_somebody(self):
        groups = yaml.safe_load((ROOT / "gitops/netbox/access.yml").read_text(encoding="utf-8"))[
            "groups"
        ]
        given = {
            name
            for group in groups.values()
            for permission in group["permissions"]
            if permission["object_types"] == ["extras.script"]
            for name in permission["constraints"]["name__in"]
        }
        self.assertEqual(given, NAMES)

    def test_start_shows_only_forms_there_are(self):
        tasks = value(tree("deploy/compose/netbox/netops_netbox/home.py"), "TASKS")
        self.assertLessEqual({name for name, *_ in tasks}, NAMES)

    def test_start_links_to_the_ports_there_are(self):
        plugin = tree("deploy/compose/netbox/netops_netbox/__init__.py")
        config = next(node.body for node in plugin if isinstance(node, ast.ClassDef))
        caddy = (ROOT / "deploy/compose/caddy/Caddyfile").read_text(encoding="utf-8")
        served = re.findall(
            r"PUBLIC_NAME:[^}]+\}:(\d+) \{\n\timport direct\n(?:\trespond .*\n)?\treverse_proxy ([\w-]+):",
            caddy,
        )
        served = {name: int(port) for port, name in served}
        for name, port in value(config, "default_settings")["web_ports"].items():
            with self.subTest(page=name):
                self.assertEqual((served[name], services.PORTS[name]), (port, port))
        self.assertEqual(sorted(served.values()), sorted(services.PORTS.values()))

    def test_check_now_starts_only_jobs_that_read(self):
        jobs = yaml.safe_load((ROOT / "automation/catalog.yml").read_text(encoding="utf-8"))
        checks, of_one = value(FORMS, "CHECKS"), value(FORMS, "OF_ONE_DEVICE")
        self.assertLessEqual(set(of_one), set(checks))
        for name in checks:
            job = jobs["jobs"][name]
            asked = {answer for answer in job["survey"] if jobs["surveys"][answer]["required"]}
            with self.subTest(job=name):
                self.assertEqual(job["access"], "read")
                self.assertEqual(asked, {"asset"} if name in of_one else set())


if __name__ == "__main__":
    unittest.main()
