"""AXIS inventory only. Supports the reviewed recorder registry and appliance feeds."""

import os
from ipaddress import ip_address

from defusedxml import ElementTree
from requests.auth import HTTPDigestAuth

from .model import label
from .registry import prefix
from .source import request

LIST_PATH = "/axis-cgi/externalipdeviceinfo/list.cgi"


def parse_inventory(xml, name):
    listed = ElementTree.fromstring(xml).find("./ListDevicesSuccess")
    if listed is None:
        raise ValueError("AXIS inventory unavailable")
    rows = []
    ids = set()
    for device in listed.findall("Device"):
        external_id = label(device.findtext("Id"))
        if external_id in ids:
            raise ValueError("duplicate recorder inventory ID")
        ids.add(external_id)
        display = label(device.findtext("Description") or external_id)
        address = device.findtext("Address")
        rows.append(
            {
                "name": f"{name}.{display}",
                "external_id": external_id,
                "serial": device.findtext("Serialnumber"),
                "address": label(address, 253) if address else None,
            }
        )
    return rows


def read_nvr(name, recorder):
    address = ip_address(recorder["address"])
    origin = "https://" + (str(address) if address.version == 4 else f"[{address}]") + "/axis-cgi/"
    key = prefix(name)
    auth = HTTPDigestAuth(os.environ[key + "_USER"], os.environ[key + "_PASSWORD"])
    # Some operators are granted the inventory endpoint only. Never fall back after a failed pin.
    if recorder.get("serial"):
        props = request(
            "POST",
            origin + "basicdeviceinfo.cgi",
            auth=auth,
            json={
                "apiVersion": "1.0",
                "method": "getProperties",
                "params": {"propertyList": ["SerialNumber"]},
            },
        ).json()["data"]["propertyList"]
        if props["SerialNumber"] != recorder["serial"]:
            raise ValueError("recorder identity mismatch")
    response = request(
        "GET", origin.removesuffix("/axis-cgi/") + LIST_PATH, params={"schemaversion": 2}, auth=auth
    )
    return parse_inventory(response.content, name)


def fetch(name, client, send, secret):
    if set(secret) == {"username", "password"}:
        client.auth = HTTPDigestAuth(secret["username"], secret["password"])
    elif set(secret) == {"key"}:
        client.headers["Authorization"] = "Bearer " + secret["key"]
    else:
        raise ValueError("AXIS requires digest credentials or a supported bearer key")
    return parse_inventory(send(LIST_PATH, params={"schemaversion": 2}), name)
