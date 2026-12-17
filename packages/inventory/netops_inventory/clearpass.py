"""ClearPass Policy Manager: OAuth2 and endpoint inventory, no enforcement changes."""

import json

from .model import label
from .netdisco import mac


def fetch(name, client, request, secret):
    if set(secret) == {"key"}:
        client.headers["Authorization"] = "Bearer " + secret["key"]
    elif set(secret) == {"client_id", "client_secret"}:
        token = json.loads(request("/api/oauth", {"grant_type": "client_credentials", **secret}))[
            "access_token"
        ]
        client.headers["Authorization"] = "Bearer " + label(token, 16384)
    else:
        raise ValueError("ClearPass requires client credentials or a bearer key")
    result = []
    previous = 0
    total = None
    while True:
        page = json.loads(
            request(
                "/api/endpoint",
                params={
                    "offset": len(result),
                    "limit": 500,
                    "calculate_count": "true",
                    "sort": "+id",
                },
            )
        )
        if total is None:
            total = page["count"]
        items = page["_embedded"]["items"]
        if (
            type(total) is not int
            or not 0 <= total <= 100000
            or page["count"] != total
            or not isinstance(items, list)
            or len(items) > 500
            or len(result) + len(items) > total
            or (not items and len(result) < total)
        ):
            raise ValueError("incomplete ClearPass snapshot")
        for item in items:
            key = item["id"]
            if (
                type(key) is not int
                or key <= previous
                or item["status"] not in ("Known", "Unknown", "Disabled")
            ):
                raise ValueError("ambiguous endpoint")
            previous = key
            result.append({"id": key, "mac": mac(item["mac_address"]), "status": item["status"]})
        if len(result) == total:
            return result
