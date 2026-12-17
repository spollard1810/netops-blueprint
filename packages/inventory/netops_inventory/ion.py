import json
import os

from .model import Facts
from .source import endpoint, request


def collect(device, backup):
    def get(path):
        return request(
            "GET",
            endpoint("ION_URL") + "/sdwan/" + path,
            headers={"Authorization": "Bearer " + os.environ["ION_TOKEN"]},
        ).json()

    element = get("v3.2/api/elements/" + device.element_id)
    site_id = str(element["site_id"])
    if str(element["id"]) != device.element_id or not site_id.isdecimal():
        raise ValueError("unexpected ION identity")
    ports = get(f"v4.21/api/sites/{site_id}/elements/{device.element_id}/interfaces")
    if ports.get("next_query") or ports.get("count", len(ports["items"])) > len(ports["items"]):
        raise ValueError("partial ION interface response")
    facts = Facts(
        element["model"],
        element["serial_number"],
        element["software_version"],
        tuple(p["name"] for p in ports["items"]),
    )
    snapshot = (
        json.dumps({"element": element, "interfaces": ports["items"]}, sort_keys=True).encode()
        if backup
        else None
    )
    return facts, snapshot
