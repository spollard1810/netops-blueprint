"""Which NetBox devices jobs, Netdisco and Oxidized may contact. NetBox's worker writes the list
(netops_netbox/device_list.py); this module holds the rules, without NetBox.
"""

import re
from collections import Counter
from dataclasses import asdict
from ipaddress import ip_address

from .model import PLATFORMS, Device


def entry(row, allowed):
    """(device as in model.inventory, None) or (None, why it is left out).

    `row`: name, status, address, platform, site, role, model, source, element_id, transit_ports, ap_ports as NetBox has them.
    """
    if row["status"] != "active":
        return None, f"status is {row['status']}"
    if row["platform"] not in PLATFORMS:
        return None, f"platform {row['platform'] or 'missing'} is not supported"
    address = row["address"] or ""
    inside = address and any(ip_address(address) in network for network in allowed)
    if not inside:
        if not PLATFORMS[row["platform"]].cloud:
            return None, "primary IP outside management_networks" if address else "no primary IP"
        address = ""  # listed for the jobs that ask its cloud; nothing here may contact it
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", row["name"] or ""):
        return None, "name must be lowercase letters, digits, - or _"
    number = (row["source"] or "").rpartition(":")[2]
    try:
        device = Device(
            name=row["name"],
            address=address,
            platform=row["platform"],
            site=row["site"],
            role=row["role"],
            model=row["model"],
            source_id=number if number.isdigit() else None,
            element_id=row["element_id"] or "",
            transit_ports=sorted(row["transit_ports"]),
            ap_ports=sorted(row["ap_ports"]),
        )
    except ValueError as error:
        return None, str(error)
    return asdict(device), None


def build(rows, allowed):
    """(devices sorted by name, {name: why it is left out}). Two devices with one name or address: neither."""
    devices, left_out = [], {}
    for row in rows:
        device, reason = entry(row, allowed)
        if device:
            devices.append(device)
        else:
            left_out[row["name"] or f"id {row['id']}"] = reason
    clashes = set()
    for field in ("name", "address", "source_id", "element_id"):
        uses = Counter(device[field] for device in devices if device[field])
        for index, device in enumerate(devices):
            if uses[device[field]] > 1:
                clashes.add(index)
                left_out[device["name"]] = (
                    f"{field} {device[field]} is used by {uses[device[field]]} devices"
                )
    kept = [device for index, device in enumerate(devices) if index not in clashes]
    return sorted(kept, key=lambda device: device["name"]), left_out
