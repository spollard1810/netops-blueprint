"""Operator-triggered HTTP HEAD checks for individually approved camera inventory records."""

from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException
from time import monotonic

from . import cameras, registry


def diagnostic(devices, path, annotation):
    entries = registry.read(path, devices)
    binding = entries.get("cameras", {}).get(annotation)
    if not binding or "http_check_ip" not in binding:
        raise ValueError("expected an approved camera annotation")
    name = binding["recorder"]
    key = (name, binding.get("external_id", annotation))
    snapshot = cameras.sources({"recorders": {name: entries["recorders"][name]}})
    target = available_checks({key: (binding["http_check_ip"], binding.get("serial"))}, snapshot).get(
        key
    )
    if not target:
        raise ValueError("no fresh matching camera inventory")
    return check_http(target)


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
