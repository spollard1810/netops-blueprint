"""Cisco Meraki: switches, access points and routers managed in the Meraki dashboard. Reads only.

Login: a dashboard API key (MERAKI_API_KEY) of an administrator with read-only organization access.
"""

import os
from pathlib import Path
from urllib.parse import quote, urlsplit

from netops_inventory import mapping
from netops_inventory.onboard import FIELDS
from netops_inventory.source import Refusal, https_origin, request

API = "https://api.meraki.com"
PAGES = 1000  # an answer that never ends is a fault, not an inventory


class Client:
    def __init__(self):
        # Government and some regional dashboards have an address of their own.
        self.url = https_origin("MERAKI_URL", os.getenv("MERAKI_URL") or API)
        self.headers = {
            "Authorization": f"Bearer {os.environ['MERAKI_API_KEY']}",
            "Accept": "application/json",
        }

    def items(self, path):
        """Every page of a list. The `Link` header names the next one."""
        url, rows = f"{self.url}/api/v1/{path}", []
        for _ in range(PAGES):
            try:
                answer = request("GET", url, headers=self.headers)
            except Refusal as refusal:
                if refusal.status == 401:
                    raise ValueError(
                        "Meraki refused the API key. Keys belong to a person's dashboard account; is it still active?"
                    ) from None
                if refusal.status in (403, 404):
                    raise ValueError(
                        "The API key may not read this Meraki organization, or API access is off there "
                        "(Organization > Settings > Dashboard API access)"
                    ) from None
                if refusal.status == 429:
                    raise ValueError("Meraki got too many requests; the next run tries again") from None
                raise
            rows += answer.json()
            following = answer.links.get("next", {}).get("url")
            if not following:
                return rows
            # The key goes with it, so only to where it already went.
            if urlsplit(following)[:2] != urlsplit(self.url)[:2]:
                raise ValueError("Meraki's next page is at another address")
            url = following
        raise ValueError(f"Meraki's list {path} does not end")


def load_mapping(overrides=None):
    return mapping.read(Path(__file__).with_name("mapping.yml"), "meraki", overrides).require(
        "name", "model", "platform", "role"
    )


def read(fields):
    """([{"device": ..., "network": ..., "organization": ...}], []): every device that is in a network."""
    client, rows = Client(), []
    organizations = client.items("organizations")
    if not organizations:
        raise ValueError("The Meraki API key belongs to no organization")
    for organization in organizations:
        base = f"organizations/{quote(str(organization['id']), safe='')}"
        networks = {network["id"]: network for network in client.items(f"{base}/networks?perPage=5000")}
        rows += [
            {
                "device": device,
                "network": networks.get(device.get("networkId"), {}),
                "organization": organization,
            }
            for device in client.items(f"{base}/devices?perPage=5000")
        ]
    return rows, []


def records(rows, fields):
    """The rows in our terms (netops_inventory.onboard.FIELDS)."""
    return [
        {"id": row["device"]["serial"], **{name: fields.get(name, row) for name in FIELDS}}
        for row in rows
    ]
