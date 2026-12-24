"""Facts and archives for one approved device.

Switch facts come from Netdisco's database and switch configuration archives from Oxidized
(see oxidized.py). PAN-OS and ION keep their vendor API collectors.
"""

import re

from connectors.ion import connector as ion
from netops_inventory import netdisco, panos
from netops_inventory.model import PLATFORMS, SWITCH_ROLES, Device, Facts

SWITCH_PLATFORMS = frozenset(name for name, p in PLATFORMS.items() if p.switch)


def switch(device: Device) -> bool:
    """Platform and role eligible for switch collection."""
    return device.platform in SWITCH_PLATFORMS and device.role in SWITCH_ROLES


def field(pattern, text):
    found = set(re.findall(pattern, text, re.I | re.M))
    if len(found) != 1:
        raise ValueError("unrecognized or ambiguous device response")
    return found.pop()


def first(pattern, text):
    found = re.search(pattern, text, re.I | re.M)
    if not found:
        raise ValueError("unrecognized or ambiguous device response")
    return found[1]


def switch_facts(platform: str, info: str, hardware: str = "") -> Facts:
    if platform == "eos":
        return Facts(
            # First line: "Arista DCS-7050SX3-48YC8-F"; vEOS 4.23 prints only " vEOS".
            field(r"\A\s*(?:Arista +)?(\S+)[ \t]*$", info),
            field(r"^Serial number: +(\S+)", info),
            field(r"^Software image version: +(\S+)", info),
        )
    if platform == "ios":
        return Facts(
            # A stack prints these once per member, the active switch first.
            first(r"^\s*Model Number\s*:\s*(\S+)", info),
            first(r"^\s*System Serial Number\s*:\s*(\S+)", info),
            field(
                r"^Cisco IOS XE Software, Version +([^,\s]+)"
                if "Cisco IOS XE Software, Version" in info
                else r"^Cisco IOS Software, (?:[^\n]*?\b)?Version +([^,\s]+)",
                info,
            ),
        )
    if platform == "nxos":
        pid, serial = field(r'^NAME: *"?Chassis"?,[^\n]*\nPID: *([^,\s]+)[^\n]*SN: *(\S+)', hardware)
        return Facts(pid, serial, field(r"^\s*NXOS: version +(\S+)", info))
    if platform == "aoscx":
        product = field(r"^Product Name\s*:\s*(.+)$", info)
        return Facts(
            field(r"\b(J[A-Z0-9]{5}|R[0-9A-Z]{5}|S[0-9A-Z]{5})\b", product),
            field(r"^Chassis Serial (?:Nbr|Number)\s*:\s*(\S+)", info),
            field(r"^ArubaOS-CX Version\s*:\s*(\S+)", info),
        )
    if platform == "aos":
        return Facts(
            field(r"\b(J[A-Z0-9]{5})\b", hardware),
            field(r"Serial Number\s*:\s*(\S+)", info),
            field(r"Software revision\s*:\s*(\S+)", info),
        )
    raise ValueError("unsupported switch OS")


def collect(device: Device, *, backup: bool = False) -> tuple[Facts, bytes | None]:
    if device.platform == "panos":
        return panos.collect(device, backup)
    if device.platform == "ion":
        return ion.collect(device, backup)
    if not switch(device):
        raise ValueError("endpoint is not eligible for collection")
    if backup:
        raise ValueError("switch archives are written by Oxidized, not on demand")
    return netdisco.device_facts(device), None
