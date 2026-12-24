import json
import tempfile
import unittest
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from ssl import PEM_cert_to_DER_cert

from connectors.clearpass import connector
from lab.clearpass import simulator
from lab.https import server
from netops_inventory import rest


def many(count):
    return [{"id": i, "mac_address": f"0200{i:08x}", "status": "Known"} for i in range(1, count + 1)]


class ClearPass(unittest.TestCase):
    def setUp(self):
        context = simulator()
        self.server, self.settings = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.fields = connector.load_mapping("none")

    def read(self, **settings):
        return connector.read(self.fields, self.settings | settings)

    def test_tells_what_a_device_is(self):
        rows, absent = self.read()
        records = connector.records(rows, self.fields)
        self.assertEqual(absent, [])
        self.assertEqual(
            records[0],
            {
                "mac": "00:40:8c:00:00:01",
                "category": "Camera",
                "maker": "Axis",
                "product": "Axis Network Camera",
                "hostname": "axis-00408c000001",
                "access": "Known",
            },
        )
        self.assertEqual([r["category"] for r in records[1:]], ["Computer", None, None])
        self.assertIsNone(records[3]["mac"])

    def test_an_older_version_still_gives_the_rest(self):
        self.server.profiles = False
        rows, absent = self.read()
        self.assertEqual(len(rows), 4)
        self.assertIn("profile.device_category", absent)
        self.assertEqual(connector.records(rows, self.fields)[0]["access"], "Known")

    def test_reads_every_page(self):
        self.server.endpoints = many(2500)
        self.assertEqual([row["id"] for row in self.read()[0]], list(range(1, 2501)))
        self.assertEqual([call["offset"] for call in self.server.calls], ["0", "1000", "2000"])
        self.assertEqual({call["limit"] for call in self.server.calls}, {"1000"})
        self.assertEqual(len(self.server.tokens), 1)
        self.server.endpoints = []
        self.assertEqual(self.read(), ([], []))

    def test_new_endpoints_while_reading_are_fine_but_a_short_list_is_not(self):
        self.server.endpoints = many(1500)

        def arrive():
            self.server.endpoints = many(len(self.server.endpoints) + 1)

        self.server.between = arrive
        self.assertGreaterEqual(len(self.read()[0]), 1501)
        self.server.between, self.server.endpoints = lambda: None, many(1500)
        whole = self.server.page
        self.server.page = lambda query: (
            200,
            whole(query)[1] | ({"_embedded": {"items": []}} if query["offset"] == "1000" else {}),
        )
        with self.assertRaisesRegex(ValueError, "only 1000 of 1500"):
            self.read()
        self.server.page = lambda query: whole(query | {"offset": "0"})
        with self.assertRaisesRegex(ValueError, "same page"):
            self.read()

    def test_refusals_say_what_to_do_and_show_no_secret(self):
        with self.assertRaisesRegex(ValueError, "client ID or the client secret") as caught:
            self.read(CLEARPASS_CLIENT_SECRET="canary")
        self.assertNotIn("canary", str(caught.exception))
        self.server.may_read = False
        with self.assertRaisesRegex(ValueError, "may not read /api/endpoint"):
            self.read()
        with self.assertRaisesRegex(ValueError, "no login stored.*CLEARPASS_URL"):
            connector.read(self.fields, {})
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            self.read(CLEARPASS_URL="http://clearpass.example.net")

    def test_a_self_signed_certificate_is_accepted_only_by_its_fingerprint(self):
        pem = Path(self.settings["CLEARPASS_CA"]).read_text()
        right = sha256(PEM_cert_to_DER_cert(pem)).hexdigest()
        alone = {"CLEARPASS_CA": ""}
        self.assertEqual(len(self.read(**alone, CLEARPASS_FINGERPRINT=right)[0]), 4)
        for wrong in ("AB" * 32, ""):
            with self.assertRaises(rest.requests.exceptions.SSLError):
                self.read(**alone, CLEARPASS_FINGERPRINT=wrong)


class Safety(unittest.TestCase):
    """What a hostile or broken server cannot make the reader do."""

    def ask(self, pages, respond, login=None):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, dict(self.headers)))
                status, headers, body = respond(self.path)
                data = json.dumps(body).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                return

        with tempfile.TemporaryDirectory() as folder, server(Handler) as (url, certificate):
            source = Path(folder, "thing")
            source.mkdir()
            spec = {"path": "/things", "rows": "items", "key": "id", "pages": pages}
            document = {"login": login or {"type": "bearer"}, "lists": {"things": spec}}
            (source / "connection.yml").write_text(json.dumps(document))
            settings = {"THING_URL": url, "THING_CA": certificate, "THING_TOKEN": "canary"}
            settings |= {"THING_KEY": "canary", "THING_USER": "u", "THING_PASSWORD": "p"}
            try:
                return rest.read(source, "things", settings), seen
            except (ValueError, RuntimeError) as error:
                return error, seen

    def test_the_login_never_follows_a_link_or_redirect_elsewhere(self):
        other = "https://attacker.example.net/things"
        link = {"type": "json_link", "next_url_path": "next"}
        error, seen = self.ask(link, lambda path: (200, {}, {"items": [{"id": 1}], "next": other}))
        self.assertIn("points to another server (attacker.example.net)", str(error))
        self.assertNotIn("canary", str(error))
        self.assertEqual(len(seen), 1)
        error, seen = self.ask({"type": "single_page"}, lambda path: (302, {"Location": other}, {}))
        self.assertIn("302", str(error))
        self.assertEqual(len(seen), 1)

    def test_other_ways_to_sign_in_and_to_page(self):
        def linked(path):
            if "page=2" in path:
                return 200, {}, {"items": [{"id": 2}]}
            return 200, {"Link": '</things?page=2>; rel="next"'}, {"items": [{"id": 1}]}

        for login, name, value in (
            ({"type": "bearer"}, "Authorization", "Bearer canary"),
            ({"type": "api_key", "header": "X-Api-Key"}, "X-Api-Key", "canary"),
            ({"type": "http_basic"}, "Authorization", "Basic dTpw"),
        ):
            rows, seen = self.ask({"type": "header_link"}, linked, login)
            self.assertEqual(rows, [{"id": 1}, {"id": 2}])
            self.assertEqual({headers.get(name) for _, headers in seen}, {value})

    def test_a_busy_server_is_asked_again(self):
        answers = iter([(429, {"Retry-After": "0"}, {}), (200, {}, {"items": [{"id": 1}]})])
        rows, seen = self.ask({"type": "single_page"}, lambda path: next(answers))
        self.assertEqual((rows, len(seen)), ([{"id": 1}], 2))

    def test_nothing_is_reported_to_anybody(self):
        self.ask({"type": "single_page"}, lambda path: (200, {}, {"items": []}))
        from dlt.common.runtime import telemetry

        self.assertFalse(telemetry.is_telemetry_started())


if __name__ == "__main__":
    unittest.main()
