import json
import os
import unittest
from ipaddress import ip_network
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from connectors.meraki import connector
from netops_inventory import onboard
from netops_inventory.source import Refusal

SAMPLE = json.loads(Path(connector.__file__).with_name("sample.json").read_text(encoding="utf-8"))
API = "https://api.meraki.com/api/v1/"


class Meraki(unittest.TestCase):
    """The dashboard as its published description says it answers: bearer key, bare lists, `Link` for the next page."""

    def setUp(self):
        base = API + "organizations/1/"
        self.pages = {
            API + "organizations": ([{"id": "1", "name": "Example"}], None),
            base + "networks?perPage=5000": ([SAMPLE[0]["network"]], None),
            base + "devices?perPage=5000": (
                [row["device"] for row in SAMPLE[:2]],
                base + "devices?startingAfter=2",
            ),
            base + "devices?startingAfter=2": ([SAMPLE[2]["device"]], None),
        }
        self.refuse = None

        def request(method, url, headers):
            self.assertEqual((method, headers["Authorization"]), ("GET", "Bearer key-canary"))
            if self.refuse:
                raise Refusal(self.refuse)
            rows, following = self.pages[url]
            return SimpleNamespace(
                json=lambda: rows, links={"next": {"url": following}} if following else {}
            )

        for patcher in (
            patch.object(connector, "request", request),
            patch.dict(os.environ, MERAKI_API_KEY="key-canary"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_devices_get_their_site_and_no_management_address(self):
        fields = connector.load_mapping("none")
        rows, _ = connector.read(fields)
        self.assertEqual(rows, SAMPLE)
        placed = onboard.place(connector.records(rows, fields), [ip_network("198.51.100.0/24")])
        point, switch, camera = placed["devices"]
        self.assertEqual(
            (
                point["id"],
                point["name"],
                point["site"],
                point["platform"],
                point["role"],
                point["blocking"],
            ),
            ("Q2XX-AAAA-0001", "harbor-ap-01", "harbor", "meraki", "access-point", []),
        )
        self.assertEqual(
            (switch["name"], switch["role"], switch["blocking"]), ("q2xx-aaaa-0002", "access", [])
        )
        self.assertIn("unsupported model: MV12", camera["blocking"])

    def test_the_key_is_never_sent_elsewhere_or_shown(self):
        devices = API + "organizations/1/devices?perPage=5000"
        for other in ("https://evil.example/api/v1/x", "http://api.meraki.com/api/v1/x"):
            self.pages[devices] = (self.pages[devices][0], other)
            with self.assertRaisesRegex(ValueError, "another address"):
                connector.read(None)
        for status, reason in (
            (401, "refused the API key"),
            (403, "may not read"),
            (429, "too many requests"),
        ):
            self.refuse = status
            with self.assertRaisesRegex(ValueError, reason) as caught:
                connector.read(None)
            self.assertNotIn("key-canary", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
