import base64
import contextlib
import json
import os
import socket
import ssl
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from lab.https import server
from netops import api_fetch

TOKEN = "synthetic-token-7f3a"


def reply(document, status=200, body=None, **headers):
    body = json.dumps(document).encode() if body is None else body
    named = {"Content-Type": "application/json", "Content-Length": str(len(body))}
    named.update({name.replace("_", "-"): item for name, item in headers.items()})
    return status, named, body


def devices(*ids, **extra):
    return {"data": [{"id": number} for number in ids], **extra}


def definition(mode="none", max_pages=1, query=None, headers=None, rate=20, **pagination):
    return {
        "profile": "inventory_read",
        "identity": "id",
        "mappings": [],
        "operation": {
            "method": "GET",
            "path": "/devices",
            "status": "200",
            "media": "application/json",
            "records": "data",
        },
        "request": {
            "query": {"site": "lab"} if query is None else query,
            "headers": {"X-View": "inventory"} if headers is None else headers,
            "timeout": 1,
            "rate": rate,
            "pagination": {"mode": mode, "max_pages": max_pages, **pagination},
        },
    }


class Fetch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                cls.seen.append((self.path, self.headers, time.monotonic()))
                query = {name: items[0] for name, items in parse_qs(urlsplit(self.path).query).items()}
                status, headers, body = cls.route(query)
                with contextlib.suppress(OSError):  # the client may have given up
                    self.send_response(status)
                    for name, item in headers.items():
                        self.send_header(name, item)
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *args):
                pass

        running = server(Handler)
        cls.url, cls.certificate = running.__enter__()
        cls.addClassCleanup(running.__exit__, None, None, None)

    def setUp(self):
        type(self).seen = []
        self.answer(lambda query: reply(devices(1)))
        environment = patch.dict(
            os.environ, {"REQUESTS_CA_BUNDLE": self.certificate, "NETOPS_API_TOKEN": TOKEN}
        )
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("NETOPS_API_USER", "NETOPS_API_PASSWORD"):
            os.environ.pop(name, None)

    def answer(self, route):
        type(self).route = staticmethod(route)
        self.seen.clear()

    def profile(self, **changes):
        return {
            "id": "inventory_read",
            "path": "/devices",
            "url": self.url,
            "auth": "bearer",
            "owner": "network",
            "timeout": 5,
            "rate": 20,
            "max_pages": 10,
            "query": {"site": "lab"},
            "headers": {"X-View": "inventory"},
        } | changes

    def refused(self, message, asked=None, profile=None):
        with self.assertRaisesRegex(ValueError, message) as caught:
            api_fetch.fetch(asked or definition(), profile or self.profile())
        for private in (TOKEN, self.url, "private-detail"):
            self.assertNotIn(private, str(caught.exception))

    def test_each_login_sends_only_its_own_credential(self):
        os.environ |= {"NETOPS_API_USER": "reader", "NETOPS_API_PASSWORD": "pass:word"}
        basic = "Basic " + base64.b64encode(b"reader:pass:word").decode()
        for auth, extra, header, expected in (
            ("bearer", {}, "Authorization", f"Bearer {TOKEN}"),
            ("api_key", {}, "X-API-Key", TOKEN),
            ("api_key", {"header": "X-Org-Key"}, "X-Org-Key", TOKEN),
            ("basic", {}, "Authorization", basic),
            ("none", {}, "Authorization", None),
        ):
            with self.subTest(auth=auth, extra=extra):
                self.seen.clear()
                documents = api_fetch.fetch(definition(), self.profile(auth=auth, **extra))
                self.assertEqual(documents, [devices(1)])
                path, headers, _ = self.seen[0]
                self.assertEqual(path, "/devices?site=lab")
                self.assertEqual((headers[header], headers["X-View"]), (expected, "inventory"))

    def test_a_missing_credential_has_no_fallback(self):
        os.environ |= {"NETOPS_API_USER": "reader", "NETOPS_API_PASSWORD": "word"}
        del os.environ["NETOPS_API_TOKEN"]
        self.refused("credentials are not set")
        self.assertEqual(self.seen, [])

    def test_a_missing_token_stops_before_transport(self):
        del os.environ["NETOPS_API_TOKEN"]
        for auth in ("bearer", "api_key"):
            with (
                self.subTest(auth=auth),
                patch.object(api_fetch.http.client, "HTTPSConnection") as transport,
            ):
                self.refused("credentials are not set", profile=self.profile(auth=auth))
                transport.assert_not_called()

    def test_nothing_outside_the_profile_is_sent(self):
        other_path = definition()
        other_path["operation"]["path"] = "/users"
        post = definition()
        post["operation"]["method"] = "POST"
        # No login is set: the refusal must come before credentials are read.
        del os.environ["NETOPS_API_TOKEN"]
        for asked, profile in (
            (definition(query={"site": "prod"}), None),
            (definition(query={}), None),
            (definition(query={"site": "lab", "all": "1"}), None),
            (definition(headers={}), None),
            (definition(headers={"X-View": "admin"}), None),
            (definition(headers={"X-View": "inventory", "X-All": "1"}), None),
            (definition(), self.profile(query={"site": "lab", "role": "edge"})),
            (definition(), self.profile(headers={"X-View": "inventory", "X-Tenant": "lab"})),
            (definition("page", 2, parameter="site"), None),
            (definition("cursor", 2, parameter="Site", next="next"), None),
            (definition("link", 2, parameter="site"), None),
            (definition("page", 2, query={"page": "7"}), self.profile(query={"page": "7"})),
            (definition(), self.profile(id="other_read")),
            (definition("page", 11), None),
            (definition(), self.profile(rate=1)),
            (other_path, None),
            (post, None),
            (definition(), self.profile(url=self.url.replace("https:", "http:"))),
        ):
            with self.subTest(asked=asked, profile=profile):
                self.refused("profile|collides|GET", asked, profile)
        self.assertEqual(self.seen, [])

    def test_an_untrusted_certificate_gets_no_request(self):
        del os.environ["REQUESTS_CA_BUNDLE"]
        self.refused("TLS")
        self.assertEqual(self.seen, [])

    def test_pages_are_read_until_an_empty_one(self):
        self.answer(lambda query: reply(devices(*{"1": [1, 2], "2": [3]}.get(query["page"], []))))
        documents = api_fetch.fetch(definition("page", 3), self.profile())
        self.assertEqual(documents, [devices(1, 2), devices(3)])
        self.assertEqual(
            [path for path, *_ in self.seen], [f"/devices?site=lab&page={n}" for n in (1, 2, 3)]
        )

    def test_cursors_are_followed_to_the_end(self):
        for last in ({"next": None}, {"next": ""}):
            with self.subTest(last=last):
                self.answer(
                    lambda query, last=last: reply(
                        devices(2, **last) if "after" in query else devices(1, next="a&b=c")
                    )
                )
                asked = definition("cursor", 2, parameter="after", next="next")
                self.assertEqual(
                    api_fetch.fetch(asked, self.profile(pagination_parameters=["after"])),
                    [devices(1, next="a&b=c"), devices(2, **last)],
                )
                self.assertEqual(
                    parse_qs(urlsplit(self.seen[1][0]).query), {"site": ["lab"], "after": ["a&b=c"]}
                )

    def test_links_on_the_same_origin_path_and_query_are_followed(self):
        link = f'<{self.url}/devices?site=lab&page=2>; rel="next", <{self.url}/devices?site=lab>; rel="first"'
        self.answer(
            lambda query: reply(devices(2)) if "page" in query else reply(devices(1), Link=link)
        )
        self.assertEqual(
            api_fetch.fetch(definition("link", 2), self.profile()), [devices(1), devices(2)]
        )
        self.answer(
            lambda query: reply(
                devices(2, next=None) if "page" in query else devices(1, next="?site=lab&page=2")
            )
        )
        documents = api_fetch.fetch(definition("link", 2, next="next"), self.profile())
        self.assertEqual(len(documents), 2)

    def test_unsafe_links_are_never_requested(self):
        for target in (
            "https://elsewhere.invalid/devices?site=lab&page=2",
            self.url.replace("https:", "http:") + "/devices?site=lab&page=2",
            self.url.replace("https://", "https://user@") + "/devices?site=lab&page=2",
            "/users?site=lab&page=2",
            "/devices?page=2",
            "/devices?site=prod&page=2",
            "/devices?site=lab&page=2&expand=all",
            "/devices?site=lab&page=2&token=private-detail",
            "/devices?site=lab&page=2&page=3",
            "/devices?site=lab",
        ):
            with self.subTest(target=target):
                self.answer(
                    lambda query, target=target: reply(devices(1), Link=f"<{target}>; rel=next")
                )
                self.refused("API", definition("link", 3))
                self.assertEqual(len(self.seen), 1)

    def test_a_link_cannot_rewrite_a_filter_named_like_a_page_key(self):
        filtered = {"offset": "100"}
        for target in ("/devices?offset=200&page=2", "/devices?page=2", "/devices?offset=100&Offset=0"):
            with self.subTest(target=target):
                self.answer(
                    lambda query, target=target: reply(devices(1), Link=f"<{target}>; rel=next")
                )
                self.refused(
                    "approved query",
                    definition("link", 3, query=filtered),
                    self.profile(query=filtered),
                )
                self.assertEqual(len(self.seen), 1)

    def test_a_paging_key_the_profile_does_not_approve_is_never_sent(self):
        del os.environ["NETOPS_API_TOKEN"]
        custom = self.profile(pagination_parameters=["after"])
        for asked, profile in (
            (definition("cursor", 2, parameter="after", next="next"), None),
            (definition("page", 2, parameter="_method"), None),
            (definition("page", 2, parameter="Page"), None),
            (definition("link", 2, parameter="expand"), None),
            (definition("page", 2, parameter="expand"), custom),
            # A profile's own list replaces the default names, the implied one of the mode included.
            (definition("page", 2), custom),
            (definition("cursor", 2, next="next"), self.profile(pagination_parameters=[])),
        ):
            with self.subTest(asked=asked, profile=profile):
                self.refused("parameter is not approved", asked, profile)
        self.assertEqual(self.seen, [])

    def test_a_profile_cannot_approve_paging_over_its_own_filter(self):
        for name in ("site", "Site"):
            with self.subTest(name=name):
                self.refused(
                    "invalid API profile",
                    definition("page", 2, parameter=name),
                    self.profile(pagination_parameters=[name]),
                )
        self.assertEqual(self.seen, [])

    def test_a_next_link_sets_a_custom_key_only_when_the_profile_approves_it(self):
        self.answer(
            lambda query: (
                reply(devices(2))
                if "after" in query
                else reply(devices(1), Link="</devices?site=lab&after=2>; rel=next")
            )
        )
        self.refused("approved query", definition("link", 2))
        self.assertEqual(len(self.seen), 1)
        custom = self.profile(pagination_parameters=["after"])
        for asked in (definition("link", 2), definition("link", 2, parameter="after")):
            with self.subTest(asked=asked):
                self.assertEqual(api_fetch.fetch(asked, custom), [devices(1), devices(2)])

    def test_a_failing_later_page_returns_nothing(self):
        first = devices(1, next="two")
        for message, second in (
            ("request failed", reply({"error": "private-detail"}, 500)),
            ("quota", reply({}, 429)),
            ("authorization", reply({}, 401)),
            ("redirect", reply({}, 302, Location=f"{self.url}/devices")),
            ("valid JSON", reply(None, body=b'{"data": [')),
            ("valid JSON", reply(None, body=b'{"data": [], "data": []}')),
            ("valid JSON", reply(None, body=b'{"data": [{"id": NaN}]}')),
            ("media type", reply(devices(2), Content_Type="text/html")),
            ("incomplete", reply(devices(2), Content_Length="4096")),
            ("duplicate record", reply(devices(1, next=None))),
            ("loop", reply(devices(2, next="two"))),
            ("page limit", reply(devices(2, next="three"))),
        ):
            with self.subTest(message=message):
                self.answer(lambda query, second=second: second if "cursor" in query else reply(first))
                self.refused(message, definition("cursor", 2, next="next"))
                self.assertEqual(len(self.seen), 2)

    def test_a_collection_that_may_be_cut_short_is_refused(self):
        self.answer(lambda query: reply(devices(1), Link="</devices?site=lab&page=2>; rel=next"))
        self.refused("more pages")
        self.answer(lambda query: reply(devices(1)))
        self.refused("lacks the pagination field", definition("cursor", 2, next="next"))
        self.refused("duplicate record", definition("page", 3))
        # A later page that drops the field is not a last page either.
        for mode in ("cursor", "link"):
            with self.subTest(mode=mode):
                first = devices(1, next="?site=lab&cursor=2")
                self.answer(
                    lambda query, first=first: reply(devices(2) if "cursor" in query else first)
                )
                self.refused("lacks the pagination field", definition(mode, 3, next="next"))
                self.assertEqual(len(self.seen), 2)

    def test_a_slow_answer_times_out(self):
        def slow(query):
            time.sleep(1.2)
            return reply(devices(1))

        self.answer(slow)
        self.refused("timed out")

    def slowly(self, handshake, *pieces):
        """The address of a server that waits before the TLS handshake, then a little before each piece of its answer."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate, Path(self.certificate).with_name("lab.key"))
        listener = socket.create_server(("127.0.0.1", 0))
        listener.settimeout(10)

        def serve():
            with contextlib.suppress(OSError), listener, listener.accept()[0] as plain:
                time.sleep(handshake)
                with context.wrap_socket(plain, server_side=True) as peer:
                    peer.recv(65536)
                    for piece in pieces:
                        time.sleep(0.2)
                        peer.sendall(piece)

        worker = threading.Thread(target=serve)
        worker.start()
        self.addCleanup(worker.join)
        return f"https://127.0.0.1:{listener.getsockname()[1]}"

    def test_one_time_limit_covers_a_whole_page(self):
        body = json.dumps(devices(1)).encode()
        head = (
            f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode()

        def bits(data):
            return [data[start : start + 2] for start in range(0, len(data), 2)]

        # No single wait reaches the limit of a second; all of them together do.
        for name, handshake, pieces in (
            ("handshake and answer", 0.9, [head[:9], head[9:20], head[20:], body[:5], body[5:]]),
            ("status line and headers", 0, [*bits(head), body]),
            ("body", 0, [head, *bits(body)]),
        ):
            with self.subTest(name):
                url, started = self.slowly(handshake, *pieces), time.monotonic()
                self.refused("timed out", profile=self.profile(url=url))
                self.assertLess(time.monotonic() - started, handshake + 0.2 * len(pieces))

    def test_the_handshake_has_only_what_connecting_left_of_the_limit(self):
        connect = socket.create_connection

        def late(*args, **kwargs):
            time.sleep(0.9)
            return connect(*args, **kwargs)

        url, started = self.slowly(1.2), time.monotonic()
        with patch.object(socket, "create_connection", late):
            self.refused("timed out", profile=self.profile(url=url))
        self.assertLess(time.monotonic() - started, 1.8)

    def test_every_page_has_the_time_limit_for_itself(self):
        def slow(query):
            time.sleep(0.4)
            return reply(devices(*{"1": [1], "2": [2]}.get(query["page"], [])))

        self.answer(slow)
        self.assertEqual(
            api_fetch.fetch(definition("page", 3), self.profile()), [devices(1), devices(2)]
        )

    def test_requests_are_spaced_by_the_rate(self):
        self.answer(lambda query: reply(devices(*([1] if query["page"] == "1" else []))))
        api_fetch.fetch(definition("page", 2, rate=5), self.profile())
        self.assertGreaterEqual(self.seen[1][2] - self.seen[0][2], 0.1)

    def test_a_denied_login_reports_status_and_page_without_the_answer(self):
        first = devices(1, next="two")
        for status, page in ((401, 1), (403, 1), (401, 2), (403, 2)):
            with self.subTest(status=status, page=page):
                denied = reply({"error": f"{TOKEN} private-detail"}, status, X_Echo="private-detail")
                self.answer(
                    lambda query, page=page, denied=denied: (
                        denied if page == 1 or "cursor" in query else reply(first)
                    )
                )
                with self.assertRaises(api_fetch.AuthorizationFailure) as caught:
                    api_fetch.fetch(definition("cursor", 2, next="next"), self.profile())
                self.assertEqual((caught.exception.status, caught.exception.page), (status, page))
                self.assertEqual(str(caught.exception), "API authorization failed")
                self.assertEqual(len(self.seen), page)

    def test_every_page_must_carry_the_approved_api_version(self):
        asked = definition("cursor", 2, next="next")
        asked["operation"]["api_version"] = "2.0"
        profile = self.profile(api_version="2.0")
        first, last = devices(1, next="two"), devices(2, next=None)
        good = reply(first, X_API_Version="2.0")
        self.answer(lambda query: reply(last, X_API_Version="2.0") if "cursor" in query else good)
        self.assertEqual(api_fetch.fetch(asked, profile), [first, last])
        for second in (
            reply(last),
            reply(last, X_API_Version="2.1"),
            reply(last, X_API_Version="2.0, private-detail"),
        ):
            with self.subTest(headers=second[1]):
                self.answer(lambda query, second=second: second if "cursor" in query else good)
                self.refused("version differs", asked, profile)
                self.assertEqual(len(self.seen), 2)

    def test_another_definition_version_is_refused_before_any_request(self):
        del os.environ["NETOPS_API_TOKEN"]
        for version in (None, "2.1"):
            asked = definition()
            if version is not None:
                asked["operation"]["api_version"] = version
            with self.subTest(version=version):
                profile = self.profile(api_version="2.0")
                with self.assertRaisesRegex(ValueError, "version differs"):
                    api_fetch.check_binding(asked, profile)
                self.refused("version differs", asked, profile)
        self.assertEqual(self.seen, [])


class Settings(unittest.TestCase):
    def test_binding_is_checked_without_credentials_or_network(self):
        profile = {
            "id": "inventory_read",
            "path": "/devices",
            "url": "https://inventory.example.invalid",
            "auth": "bearer",
            "owner": "network",
            "timeout": 1,
            "rate": 20,
            "max_pages": 1,
            "query": {"site": "lab"},
            "headers": {"X-View": "inventory"},
        }
        with (
            patch.dict(os.environ, clear=True),
            patch.object(api_fetch.http.client, "HTTPSConnection") as transport,
        ):
            api_fetch.check_binding(definition(), profile)
            for asked in (
                definition(query={}),
                definition(headers={}),
                definition(rate=21),
                definition("page", 2),
            ):
                with self.subTest(asked=asked), self.assertRaises(ValueError):
                    api_fetch.check_binding(asked, profile)
            transport.assert_not_called()

    def test_only_reviewed_source_paths_become_the_management_address(self):
        profile = {
            "id": "inventory_read",
            "path": "/devices",
            "url": "https://inventory.example.invalid",
            "auth": "bearer",
            "owner": "network",
            "timeout": 1,
            "rate": 20,
            "max_pages": 1,
            "query": {"site": "lab"},
            "headers": {"X-View": "inventory"},
        }

        def managed(source):
            return definition() | {
                "mappings": [
                    {"source": source, "destination": "device.management_ip", "transforms": []}
                ]
            }

        api_fetch.check_binding(managed("IPAddress"), profile | {"management_sources": ["IPAddress"]})
        reviewed = profile | {"management_sources": ["details.IPAddress"]}
        api_fetch.check_binding(managed("details.IPAddress"), reviewed)
        for source, approval in (
            ("IPAddress", profile),
            ("details.IPAddress", profile),
            ("ipaddress", profile),
            ("PrimaryIP", profile),
            ("IPAddress", reviewed),
            ("details", reviewed),
            ("IPAddress", profile | {"management_sources": []}),
        ):
            with (
                self.subTest(source=source, approval=approval),
                self.assertRaisesRegex(ValueError, "management address source"),
            ):
                api_fetch.check_binding(managed(source), approval)

    def test_request_settings_refuse_credentials_and_unbounded_values(self):
        good = definition("cursor", 100, parameter="pageToken", next="meta.next")["request"]
        api_fetch.check_request(good)
        for change in (
            {"query": {"api_key": "x"}},
            {"query": {"access_token": "x"}},
            {"headers": {"Authorization": "x"}},
            {"headers": {"Cookie": "x"}},
            {"headers": {"X-View": "a\r\nX-Other: b"}},
            {"timeout": 61},
            {"rate": True},
            {"pagination": {"mode": "cursor", "max_pages": 2}},
            {"pagination": {"mode": "page", "max_pages": 101}},
            {"pagination": {"mode": "page", "max_pages": 2, "parameter": "token"}},
            {"pagination": {"mode": "all", "max_pages": 2}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                api_fetch.check_request(good | change)

    def test_only_reviewed_https_origins_load_as_profiles(self):
        good = {
            "id": "inventory_read",
            "path": "/devices",
            "url": "https://inventory.example.invalid",
            "auth": "bearer",
            "owner": "network",
            "timeout": 10,
            "rate": 1,
            "max_pages": 10,
            "query": {},
            "headers": {},
        }
        with tempfile.TemporaryDirectory() as temp, contextlib.chdir(temp):
            path = Path("automation/api-profiles.json")
            path.parent.mkdir()
            path.write_text(json.dumps({"inventory_read": good}), encoding="utf-8")
            self.assertEqual(api_fetch.profiles(), {"inventory_read": good})
            custom = good | {
                "pagination_parameters": ["pageToken", "$skip"],
                "management_sources": ["details.IPAddress"],
                "origin": "urn:solarwinds:orion.example.invalid",
                "stable_ids": True,
            }
            path.write_text(json.dumps({"inventory_read": custom}), encoding="utf-8")
            self.assertEqual(api_fetch.profiles(), {"inventory_read": custom})
            for change in (
                {"pagination_parameters": "after"},
                {"pagination_parameters": [1]},
                {"pagination_parameters": [["after"]]},
                {"pagination_parameters": ["after", "after"]},
                {"pagination_parameters": ["a&b"]},
                {"pagination_parameters": ["access_token"]},
                {"management_sources": "IPAddress"},
                {"management_sources": [None]},
                {"management_sources": [""]},
                {"management_sources": ["details..IPAddress"]},
                {"management_sources": ["devices[].IPAddress"]},
                {"management_sources": ["IPAddress", "IPAddress"]},
                {"management_source": ["IPAddress"]},
                {"origin": "solarwinds"},
                {"origin": "urn:solarwinds:orion server"},
                {"origin": None},
                {"stable_ids": "yes"},
                {"stable_ids": 1},
                {"id": "other"},
                {"url": "http://inventory.example.invalid"},
                {"url": "https://user:word@inventory.example.invalid"},
                {"url": "https://inventory.example.invalid/api"},
                {"url": "https://inventory.example.invalid:99999"},
                {"path": "/devices?all=1"},
                {"path": "/a/../devices"},
                {"header": "X-Key"},
                {"api_version": ""},
                {"api_version": 2},
                {"api_version": " 2.0"},
                {"api_version": "2" * 65},
                {"query": {"password": "x"}},
                {"password": "x"},
            ):
                with self.subTest(change=change):
                    path.write_text(json.dumps({"inventory_read": good | change}), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        api_fetch.profiles()


if __name__ == "__main__":
    unittest.main()
