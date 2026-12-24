"""Fetch a complete inventory from a pinned HTTPS origin; never follow equipment addresses."""

from pathlib import Path
from urllib.parse import urlsplit

import requests

from connectors.clearpass import connector as clearpass
from connectors.solarwinds import connector as swis
from netops_inventory import axis
from netops_inventory.model import identifier

HANDLERS = {"axis": axis.fetch, "solarwinds": swis.fetch}
KINDS = {*HANDLERS, "clearpass"}


def validate(source):
    if source.keys() - {"kind", "url", "site", "ca_file", "enabled"}:
        raise ValueError("unknown source setting; keep credentials in Vault")
    origin = urlsplit(source["url"])
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username is not None
        or origin.port == 0
        or origin.path not in ("", "/")
        or origin.query
        or origin.fragment
        or "\\" in origin.netloc
    ):
        raise ValueError("source URL must be an HTTPS origin")
    if source["kind"] not in KINDS:
        raise ValueError("unsupported source")
    if "site" in source:
        identifier(source["site"])
    if type(source.get("enabled", False)) is not bool:
        raise ValueError("boolean required")
    if "ca_file" in source and (
        not isinstance(source["ca_file"], str) or not Path(source["ca_file"]).is_absolute()
    ):
        raise ValueError("absolute CA file path required")


def fetch(name, source, secret):
    identifier(name)
    validate(source)
    kind = source["kind"]
    for value in secret.values():
        if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
            raise ValueError("invalid credential value")
    if kind == "clearpass":
        return clearpass.feed(source["url"], secret, source.get("ca_file"))
    with requests.Session() as client:
        client.trust_env = False
        client.verify = source.get("ca_file", True)
        if not client.verify:
            raise ValueError("trusted CA required")

        def request(path, body=None, params=None):
            with client.request(
                "POST" if body is not None else "GET",
                source["url"].rstrip("/") + path,
                json=body,
                params=params,
                timeout=(4, 30),
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code != 200:
                    raise RuntimeError(f"{kind} returned HTTP {response.status_code}")
                data = bytearray()
                for chunk in response.iter_content(65536):
                    if len(data) + len(chunk) > 8 * 1024 * 1024:
                        raise ValueError("inventory page exceeds 8 MiB")
                    data.extend(chunk)
                return data

        return HANDLERS[kind](name, client, request, secret)
