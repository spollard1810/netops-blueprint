"""The template editor's loopback host: what it serves, what it refuses, and the shipped example."""

import contextlib
import http.client
import json
import re
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from netops import api_access, api_editor, api_fetch

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "api"
SPEC = (EXAMPLES / "openapi.json").read_text(encoding="utf-8")
SAMPLE = (EXAMPLES / "sample.json").read_text(encoding="utf-8")
DEFINITION = json.loads((EXAMPLES / "device_inventory.json").read_text(encoding="utf-8"))
PROFILE = {
    "id": "inventory_read",
    "path": "/devices",
    "url": "https://inventory.example.invalid",
    "auth": "api_key",
    "header": "X-Private-Key-Header",
    "management_sources": ["IPAddress"],
    "owner": "network",
    "timeout": 10,
    "rate": 1,
    "max_pages": 10,
    "query": {},
    "headers": {},
}
ME = "editor_person"


def policy(people):
    return json.dumps({"people": people}).encode()


GRANT = policy({ME: {"profiles": ["inventory_read"]}})


def grant(case, document=GRANT):
    """Stand in for the OS account and the policy file; the checks on what they say stay real."""
    case.enterContext(mock.patch.object(api_access, "_login", return_value=ME))
    return case.enterContext(mock.patch.object(api_access, "_read_policy", return_value=document))


def setUpModule():
    unittest.enterModuleContext(contextlib.chdir(ROOT))


@contextlib.contextmanager
def serving(test_profile=None):
    with api_editor.EditorServer(test_profile=test_profile) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def request(port, method, path, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        return response.status, response.headers, response.read()
    finally:
        connection.close()


def post(port, token, path, payload, **overrides):
    """A request as the editor page sends it; an override of None drops that header."""
    headers = {
        "Origin": f"http://127.0.0.1:{port}",
        "X-NetOps": "editor",
        "X-Editor-Session": token,
        "Content-Type": "application/json",
    }
    headers.update({name.replace("_", "-"): value for name, value in overrides.items()})
    headers = {name: value for name, value in headers.items() if value is not None}
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    status, _, answer = request(port, "POST", path, body, headers)
    return status, answer


def get_config(port, token, **headers):
    headers = {"X-Editor-Session": token, **headers}
    return request(port, "GET", "/api/config", headers=headers)


class EditorTest(unittest.TestCase):
    def setUp(self):
        self.policy = grant(self)
        self.profiles = self.patch("profiles", {"inventory_read": PROFILE})
        self.fetch = self.patch("fetch", [json.loads(SAMPLE)])

    def patch(self, name, result):
        patcher = mock.patch.object(api_fetch, name, return_value=result)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_config_shows_only_the_safe_part_of_a_profile(self):
        with serving() as server:
            status, headers, body = get_config(server.server_port, server.session.token)
        self.assertEqual(status, 200)
        config = json.loads(body)
        self.assertEqual(
            config["profiles"],
            [
                {
                    "id": "inventory_read",
                    "path": "/devices",
                    "owner": "network",
                    "timeout": 10,
                    "rate": 1,
                    "max_pages": 10,
                    "query": {},
                    "headers": {},
                }
            ],
        )
        self.assertIsNone(config["test_profile"])
        for private in (PROFILE["url"], PROFILE["header"]):
            self.assertNotIn(private.encode(), body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIsNone(headers["Access-Control-Allow-Origin"])

    def test_other_hosts_and_origins_are_refused(self):
        with serving() as server:
            port, token = server.server_port, server.session.token
            for headers in (
                {"Host": f"rebound.example:{port}"},
                {"Host": f"localhost:{port}"},
                {"Origin": "http://other.example"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                with self.subTest(headers=headers):
                    status, _, _ = get_config(port, token, **headers)
                    self.assertEqual(status, 403)
            for overrides in (
                {"Origin": None},
                {"Origin": "null"},
                {"Origin": f"http://localhost:{port}"},
                {"Host": "rebound.example"},
                {"X_NetOps": None},
            ):
                with self.subTest(overrides=overrides):
                    status, _ = post(port, token, "/api/test", {"definition": DEFINITION}, **overrides)
                    self.assertEqual(status, 403)
            status, headers, _ = request(port, "OPTIONS", "/api/test")
            self.assertEqual(status, 501)
            self.assertIsNone(headers["Access-Control-Allow-Origin"])
        self.fetch.assert_not_called()

    def test_nothing_but_the_named_assets_is_served(self):
        with serving() as server:
            for path in (
                "/../pyproject.toml",
                "/%2e%2e/pyproject.toml",
                "/editor.js/../../pyproject.toml",
                "/tools/api_editor/editor.js",
                "/automation/api-profiles.json",
            ):
                with self.subTest(path=path):
                    self.assertEqual(request(server.server_port, "GET", path)[0], 404)

    def test_requests_are_bounded_and_strict(self):
        with serving() as server:
            port, token = server.server_port, server.session.token
            for body in (
                b'{"text": "{}", "text": "{}", "sample": true}',
                b'{"text": NaN, "sample": true}',
                b'{"text": "{}", "sample": "yes"}',
                b'{"text": "{}", "sample": true, "extra": 1}',
                b"[]",
                b"\xff",
                b"[" * 100_000,
            ):
                with self.subTest(body=body[:50]):
                    self.assertEqual(post(port, token, "/api/discover", body)[0], 400)
            status, _ = post(port, token, "/api/discover", {}, Content_Type="text/plain")
            self.assertEqual(status, 415)
            too_large = {"Content-Length": str(api_editor.MAX_BODY + 1)}
            self.assertEqual(request(port, "POST", "/api/discover", headers=too_large)[0], 413)
            payload = {"definition": DEFINITION, "sample": '{"PRIVATE-VALUE": '}
            status, answer = post(port, token, "/api/preview", payload)
            self.assertEqual(status, 400)
            self.assertNotIn(b"PRIVATE-VALUE", answer)

    def test_discovery_reproduces_the_example_operation(self):
        with serving() as server:
            port, token = server.server_port, server.session.token
            status, answer = post(port, token, "/api/discover", {"text": SPEC, "sample": False})
            self.assertEqual(status, 200)
            self.assertIn(DEFINITION["operation"], json.loads(answer)["operations"])
            status, answer = post(port, token, "/api/discover", {"text": SAMPLE, "sample": True})
            self.assertEqual(status, 200)
            self.assertNotIn(b"UNSELECTED-MARKER", answer)
            found = {
                (op["path"], op["api_version"], op["records"])
                for op in json.loads(answer)["operations"]
            }
            self.assertIn(("/", "sample", "data.devices"), found)

    def test_preview_and_export_carry_only_what_is_mapped(self):
        with serving() as server:
            port, token = server.server_port, server.session.token
            payload = {"definition": DEFINITION, "sample": SAMPLE}
            status, preview = post(port, token, "/api/preview", payload)
            self.assertEqual(status, 200)
            status, export = post(port, token, "/api/export", {"definition": DEFINITION})
            self.assertEqual(status, 200)
        result = json.loads(preview)
        self.assertEqual(result["errors"], [])
        self.assertEqual(
            [
                (
                    record["device"]["name"],
                    record["device"]["management_ip"],
                    record["endpoint"]["mac"]["addr"],
                    record["vlan"]["id"],
                    record["observation"]["timestamp"],
                )
                for record in result["records"]
            ],
            [
                ("synthetic-sw1", "192.0.2.11", "00:00:5e:00:53:01", 10, "2026-01-02T03:04:05Z"),
                ("synthetic-sw2", "192.0.2.12", "00:00:5e:00:53:02", 20, "2026-01-02T03:05:06Z"),
            ],
        )
        exported = json.loads(export)
        self.assertEqual(exported["definition"], DEFINITION)
        self.assertIn("api_device_inventory", exported["job"])
        for unmapped in (b"UNSELECTED-MARKER", b"198.51.100."):
            self.assertNotIn(unmapped, preview)
            self.assertNotIn(unmapped, export)
        self.fetch.assert_not_called()

    def test_a_chosen_owner_or_a_learned_management_address_is_never_exported_or_read(self):
        learned = [
            {**mapping, "source": "EndpointIP"}
            if mapping["destination"] == "device.management_ip"
            else mapping
            for mapping in DEFINITION["mappings"]
        ]
        with serving("inventory_read") as server:
            port, token = server.server_port, server.session.token
            for name, definition in (
                ("owner", {**DEFINITION, "owner": "someone_else"}),
                ("learned address", {**DEFINITION, "mappings": learned}),
            ):
                for path in ("/api/export", "/api/test"):
                    with self.subTest(name, path=path):
                        status, answer = post(port, token, path, {"definition": definition})
                        self.assertEqual(status, 400)
                        self.assertEqual(set(json.loads(answer)), {"error"})
        self.fetch.assert_not_called()

    def test_live_test_is_off_without_a_startup_profile(self):
        with serving() as server:
            payload = {"definition": DEFINITION}
            status, _ = post(server.server_port, server.session.token, "/api/test", payload)
        self.assertEqual(status, 400)
        self.fetch.assert_not_called()

    def test_live_test_calls_only_the_startup_profile_and_returns_counts(self):
        with serving("inventory_read") as server:
            port, token = server.server_port, server.session.token
            # A later change of the profile file does not move where the credentials go.
            self.profiles.return_value = {
                "inventory_read": {**PROFILE, "url": "https://moved.example.invalid"}
            }
            status, answer = post(port, token, "/api/test", {"definition": DEFINITION})
            self.assertEqual(status, 200)
            self.fetch.assert_called_once_with(DEFINITION, PROFILE)
            self.fetch.reset_mock()
            other = {**DEFINITION, "profile": "other_read"}
            self.assertEqual(post(port, token, "/api/test", {"definition": other})[0], 400)
            self.fetch.assert_not_called()
        result = json.loads(answer)
        self.assertEqual(set(result), {"count", "errors", "warnings", "transaction_id"})
        self.assertEqual(result["count"], 2)
        self.assertNotIn(b"synthetic-sw", answer.lower())

    def test_an_unapproved_test_profile_does_not_start(self):
        self.policy.return_value = policy({ME: {"profiles": ["other_read"]}})
        with self.assertRaises(ValueError):
            api_editor.EditorServer(test_profile="other_read")


# The child runs the real command; only the OS account and the policy file are stood in for.
CHILD = f"""
from netops import api_access, api_editor

api_access._login = lambda: {ME!r}
api_access._read_policy = lambda: {GRANT!r}
api_editor.main()
"""


class CommandTest(unittest.TestCase):
    def test_prints_a_loopback_url_that_previews_the_shipped_example(self):
        command = [sys.executable, "-c", CHILD]
        with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, text=True) as process:
            watchdog = threading.Timer(30, process.kill)
            watchdog.start()
            try:
                url = re.fullmatch(
                    r"http://127\.0\.0\.1:([0-9]+)/#session=([A-Za-z0-9_-]{43})\n",
                    process.stdout.readline(),
                )
                self.assertIsNotNone(url)
                port, token = int(url[1]), url[2]
                status, _, body = get_config(port, token)
                self.assertEqual(status, 200)
                example = json.loads(body)["example"]
                payload = {"definition": example["definition"], "sample": example["sample"]}
                status, answer = post(port, token, "/api/preview", payload)
                self.assertEqual(status, 200)
                self.assertEqual(len(json.loads(answer)["records"]), 2)
            finally:
                watchdog.cancel()
                process.kill()


if __name__ == "__main__":
    unittest.main()
