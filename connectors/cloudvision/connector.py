"""Arista CloudVision, on your own servers or as a service: the switches it manages and their running configuration.
Reads only.

Login: the token of a CloudVision service account (CLOUDVISION_URL, CLOUDVISION_TOKEN).
"""

import json
import os
from pathlib import Path
from urllib.parse import quote

from netops_inventory import mapping
from netops_inventory.onboard import slug
from netops_inventory.source import Refusal, https_origin, request

FIELDS = ("name", "serial", "mac", "model", "version", "streaming")


class Client:
    def __init__(self):
        self.url = https_origin("CLOUDVISION_URL", os.environ["CLOUDVISION_URL"])
        self.fingerprint = os.getenv("CLOUDVISION_FINGERPRINT") or None
        self.headers = {
            "Authorization": f"Bearer {os.environ['CLOUDVISION_TOKEN']}",
            "Accept": "application/json",
        }

    def get(self, path):
        try:
            answer = request("GET", self.url + path, headers=self.headers, fingerprint=self.fingerprint)
        except Refusal as refusal:
            if refusal.status == 401 or 300 <= refusal.status < 400:
                raise ValueError(
                    "CloudVision refused the token: wrong, expired, or made in another CloudVision region"
                ) from None
            if refusal.status == 403:
                raise ValueError(
                    "The CloudVision service account may not read this; it needs a role that can view devices"
                ) from None
            raise
        return answer.text


def load_mapping(overrides=None):
    return mapping.read(Path(__file__).with_name("mapping.yml"), "cloudvision", overrides).require(
        *FIELDS
    )


def read(fields):
    """(every device CloudVision knows, []). It answers with one JSON object after the other, not with a list."""
    text, decoder, rows, position = (
        Client().get("/api/resources/inventory/v1/Device/all"),
        json.JSONDecoder(),
        [],
        0,
    )
    text = text.strip()
    while position < len(text):
        item, position = decoder.raw_decode(text, position)
        while position < len(text) and text[position].isspace():
            position += 1
        if "result" not in item:  # an error in the middle: the list is not complete
            raise ValueError("CloudVision stopped in the middle of its device list; try again")
        rows.append(item["result"]["value"])
    return rows, []


def records(rows, fields):
    return [{name: fields.get(name, row) for name in FIELDS} for row in rows]


def named(devices, name):
    """The one device with this NetBox name that reports to CloudVision now."""
    found = [device for device in devices if slug((device["name"] or "").split(".")[0]) == slug(name)]
    live = [device for device in found if device["streaming"] == "yes"]
    if len(live) != 1:
        raise ValueError(
            f"CloudVision has {len(live)} devices called {name}"
            if live
            else f"{name} does not report to CloudVision now, so what CloudVision has may be old"
            if found
            else f"CloudVision has no device called {name}"
        )
    return live[0]


def configuration(name, fields):
    """(the device, its running configuration as CloudVision received it)."""
    device = named(records(read(fields)[0], fields), name)
    # What Arista's own client (cvprac, get_device_configuration) calls; the newer resource APIs only link to it.
    answer = Client().get(
        f"/cvpservice/inventory/device/config?netElementId={quote(device['mac'], safe='')}"
    )
    text = json.loads(answer).get("output")
    if not text:
        raise ValueError(f"CloudVision has no running configuration of {name}")
    return device, text
