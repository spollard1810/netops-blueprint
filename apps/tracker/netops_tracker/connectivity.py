"""Operator-triggered HTTP HEAD checks for individually approved camera inventory records."""

from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException
from ipaddress import ip_address
from time import monotonic


def approved_checks(bindings, excluded):
    checks = {}
    for key, binding in bindings.items():
        if "http_check_ip" not in binding:
            continue
        address = ip_address(binding["http_check_ip"])
        if (
            str(address) != binding["http_check_ip"]
            or str(address) in excluded
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
            or address.is_reserved
            or not address.is_private
            or getattr(address, "ipv4_mapped", None)
            or "%" in str(address)
        ):
            raise ValueError("HTTP diagnostics require a reviewed internal camera IP")
        checks[key] = (str(address), binding.get("serial"))
    return checks


def available_checks(checks, sources):
    targets = {}
    if not checks:
        return targets
    for name, source in sources.items():
        if source["status"] != "Available":
            continue
        age = (datetime.now(UTC) - datetime.fromisoformat(source["checked"])).total_seconds()
        if not 0 <= age <= 600:
            continue
        for item in source["items"]:
            key = name, item["external_id"]
            if key not in checks:
                continue
            address, serial = checks[key]
            if address == item["address"] and (not serial or serial == item.get("serial")):
                targets[key] = address
    return targets


def check_http(address):
    # No proxy, credentials, redirect handling, body read, retries or alternate ports.
    start = monotonic()
    connection = HTTPConnection(address, port=80, timeout=3)
    try:
        connection.request("HEAD", "/", headers={"Connection": "close"})
        with connection.getresponse() as response:
            result = {"outcome": "responded", "status": response.status}
    except TimeoutError:
        result = {"outcome": "timeout"}
    except ConnectionRefusedError:
        result = {"outcome": "refused"}
    except (OSError, HTTPException):
        result = {"outcome": "no_response"}
    finally:
        connection.close()
    return {
        **result,
        "elapsed_ms": round((monotonic() - start) * 1000),
        "checked": datetime.now(UTC).isoformat(),
    }
