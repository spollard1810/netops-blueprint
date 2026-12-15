"""Read recorder inventories only. This collector never connects to camera addresses."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from ipaddress import ip_address

from defusedxml import ElementTree
from requests import RequestException
from requests.auth import HTTPDigestAuth

from .model import identifier, label, load
from .netdisco import mac, port_power, resolve_addresses, sightings
from .registry import bindings, prefix, read
from .source import request


def _inventory(xml, name):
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
        "GET", origin + "externalipdeviceinfo/list.cgi", params={"schemaversion": 2}, auth=auth
    )
    return _inventory(response.content, name)


def pull(registry, name):
    return read_nvr(name, read(registry)["recorders"][identifier(name)])


def read_recorders(entries, snapshot=None, previous=None):
    def fetch(name):
        info = entries["recorders"][name]
        try:
            items = snapshot["recorders"][name] if snapshot is not None else read_nvr(name, info)
            if items is None:
                raise ValueError("inventory unavailable")
            return {
                "items": items,
                "checked": datetime.now(UTC).isoformat(),
                "status": "Available",
            }
        except (
            RequestException,
            RuntimeError,
            KeyError,
            ValueError,
            TypeError,
            ElementTree.ParseError,
        ):
            last = (previous or {}).get(name)
            return (
                dict(last, status="Cached")
                if last and last["checked"]
                else {"items": [], "checked": None, "status": "Unavailable"}
            )

    names = entries["recorders"]
    if snapshot is not None or len(names) < 2:
        return {name: fetch(name) for name in names}
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(names, pool.map(fetch, names), strict=True))


def inventory_rows(entries, nvrs, snapshot=None):
    annotations = bindings(entries)
    rows = []
    addresses = set()
    for recorder, source in nvrs.items():
        for item in source["items"]:
            identity = (recorder, item["external_id"])
            annotation = annotations.get(identity, {})
            issues = [] if source["status"] == "Available" else ["cached NVR inventory"]
            if annotation.get("serial") and annotation["serial"] != item.get("serial"):
                issues.append("inventory serial mismatch")
                annotation = {}
            site = item.get("site")
            if annotation.get("site") and site and annotation["site"] != site:
                issues.append("conflicting camera sites")
            address = item.get("address")
            if address:
                try:
                    address = str(ip_address(address))
                except ValueError:
                    # No DNS resolution, device connection or URL processing for inventory labels.
                    address = None
            key = mac(annotation["mac"]) if annotation.get("mac") else None
            if not key and address and "inventory serial mismatch" not in issues:
                addresses.add(address)
            rows.append(
                {
                    "name": item["name"],
                    "recorder": recorder,
                    "site": annotation.get("site") or site,
                    "external_id": identity[1],
                    "address": address,
                    "serial": item.get("serial"),
                    "mac": key,
                    "expected": annotation.get("expected"),
                    "match": "Reviewed" if key else None,
                    "last": None,
                    "issues": issues,
                }
            )
    resolved = resolve_addresses(addresses, snapshot)
    owners = {}
    for row in rows:
        if not row["mac"] and "inventory serial mismatch" not in row["issues"]:
            choices = resolved.get(row["address"], set())
            if len(choices) == 1:
                row["mac"] = next(iter(choices))
                row["match"] = "Netdisco IP"
            elif len(choices) > 1:
                row["issues"].append("ambiguous IP mapping")
        if row["mac"]:
            owners.setdefault(row["mac"], []).append(row)
        else:
            row["issues"].append("no verified MAC mapping")
    for matches in owners.values():
        if len(matches) > 1:
            for row in matches:
                row.update(mac=None, match=None)
                row["issues"].append("MAC assigned to multiple inventory entries")
    return rows


def correlate(devices, rows, snapshot=None):
    observed = sightings((r["mac"] for r in rows if r["mac"]), devices, snapshot, fleet=True)
    result = []
    for item in rows:
        row = dict(item, issues=item["issues"].copy())
        recent = observed.get(row["mac"], [])
        downstream = [r for r in recent if r.get("attachment") != "transit"]
        if recent and not downstream:
            row["issues"].append("transit observation only")
        recent = downstream
        row["last"] = recent[0] if recent else None
        if row["last"] and row["last"].get("attachment") == "wireless":
            row["issues"].append("wireless association, not a switch port")
        active = [r for r in recent if r["active"] and not r["stale"]]
        if row["mac"] and not active:
            row["issues"].append("no recent MAC observation")
        elif len(active) > 1:
            row["issues"].append("multiple active locations")
        elif active and row["expected"] and [active[0]["device"], active[0]["port"]] != row["expected"]:
            row["issues"].append("unexpected switch port")
        result.append(row)
    return result


def sources(entries, snapshot=None):
    if snapshot is None and "UPDATER_DSN" in os.environ:
        from . import updater

        if not os.environ["UPDATER_DSN"]:
            raise ValueError("empty updater connection")
        return updater.read(entries["recorders"])
    return read_recorders(entries, snapshot)


def observations(devices, entries, nvrs, snapshot=None):
    if any(source["status"] != "Available" for source in nvrs.values()):
        raise RuntimeError("incomplete or expired NVR inventory")
    rows = correlate(devices, inventory_rows(entries, nvrs, snapshot), snapshot)
    readings = port_power(rows, devices, snapshot)
    for row in rows:
        last = row["last"]
        if last and "multiple active locations" not in row["issues"]:
            reading = readings.get((last["switch"], last["port"]))
            if reading:
                row["poe"] = {
                    "status": reading["status"],
                    "discovery": str(reading["discovery"]) if reading["discovery"] else None,
                }
    return rows


def report(devices, registry, sample=None):
    entries = read(registry, devices)
    snapshot = load(sample) if sample is not None else None
    return observations(devices, entries, sources(entries, snapshot), snapshot)
