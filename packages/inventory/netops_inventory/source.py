"""Reconcile explicit NodeIDs only. A proposal never authorizes device access."""

import os
from dataclasses import asdict
from ipaddress import ip_address
from urllib.parse import urlsplit

import requests

from .model import Device


def endpoint(key: str) -> str:
    origin = os.environ[key].rstrip("/")
    url = urlsplit(origin)
    if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
        raise ValueError(f"{key} must be an HTTPS endpoint without credentials")
    return origin


class Refusal(RuntimeError):
    """The other system answered, but not with data."""

    def __init__(self, status):
        super().__init__(f"upstream returned HTTP {status}")
        self.status = status


def request(method, url, **kwargs):
    response = requests.request(method, url, allow_redirects=False, timeout=(5, 45), **kwargs)
    if not 200 <= response.status_code < 300:
        raise Refusal(response.status_code)
    return response


def proposal(devices: list[Device], rows: list[dict]) -> list[dict]:
    by_id = {str(row["NodeID"]): row for row in rows}
    if len(by_id) != len(rows) or by_id.keys() != {d.source_id for d in devices}:
        raise ValueError("SolarWinds missing, unexpected or duplicate NodeIDs; no proposal created")
    result = []
    for device in devices:
        address = str(ip_address(by_id[device.source_id]["IPAddress"]))
        result.append(asdict(Device(**(asdict(device) | {"address": address}))))
    if len({d["address"] for d in result}) != len(result):
        raise ValueError("conflicting SolarWinds IP assignments")
    return result
