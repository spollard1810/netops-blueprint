import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from connectors.solarwinds import connector as swis
from lab.appliance import fixtures
from netops.feeds import fetch, validate
from netops_inventory import clearpass


class TestFeeds(unittest.TestCase):
    def test_snapshot_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            crt = Path(tmp) / "ca.crt"
            key = Path(tmp) / "key"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=localhost",
                    "-addext",
                    "subjectAltName=IP:127.0.0.1",
                    "-keyout",
                    str(key),
                    "-out",
                    str(crt),
                ],
                capture_output=True,
                check=True,
            )
            with fixtures(crt, key) as (server, url, value):
                cfg = {"url": url, "ca_file": str(crt.resolve()), "enabled": True}
                nodes = fetch(
                    "orion", dict(cfg, kind="solarwinds"), {"username": "test", "password": value}
                )
                self.assertEqual({n["node_id"] for n in nodes}, {str(i) for i in range(1, 14)})
                self.assertTrue(all(n["review"] == "new" for n in nodes))
                records = fetch(
                    "nac", dict(cfg, kind="clearpass"), {"client_id": "demo", "client_secret": value}
                )
                self.assertEqual([r["id"] for r in records], [1, 2, 3])
                self.assertNotIn("private", str(records))
                self.assertEqual(server.calls.count("/api/endpoint"), 2)
                self.assertEqual(
                    fetch("west", dict(cfg, kind="axis"), {"key": value})[0]["name"], "west.Dock"
                )
                with self.assertRaisesRegex(RuntimeError, "401"):
                    fetch("west", dict(cfg, kind="axis"), {"key": "not-valid"})
                self.assertEqual(
                    set(server.calls),
                    {
                        "/api/endpoint",
                        "/api/oauth",
                        "/axis-cgi/externalipdeviceinfo/list.cgi",
                        "/SolarWinds/InformationService/v3/Json/Query",
                    },
                )

    def test_page_order_and_duplicate_holds(self):
        from requests import Session

        for ids in ([2, 1], [1, 1], [0, 2], [True, 2]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                swis.collect_nodes(
                    lambda sql, ids=ids, **kw: (
                        [{"Total": 2}] if "COUNT" in sql else [{"NodeID": i} for i in ids]
                    )
                )
            pages = iter(
                json.dumps(
                    {
                        "count": 2,
                        "_embedded": {
                            "items": [{"id": i, "status": "Known", "mac_address": "020000000001"}]
                        },
                    }
                )
                for i in ids
            )
            with Session() as client, self.subTest(ids=ids), self.assertRaises(ValueError):
                clearpass.fetch(
                    "nac", client, lambda *args, pages=pages, **kw: next(pages), {"key": "test"}
                )

    def test_reject_config_secrets_and_insecure_urls(self):
        for extra in [
            {"url": "http://example.invalid"},
            {"url": "https://user@example.invalid"},
            {"url": "https://example.invalid/redirect"},
            {"key": "value"},
            {"enabled": "false"},
            {"ca_file": False},
        ]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate({"url": "https://example.invalid", "kind": "solarwinds", **extra})
