"""Bounded reads for one approved management address or ION controller element."""

import os
import re

from netops_inventory import ion, panos
from netops_inventory.model import Device, Facts

DRIVERS = {
    "ios": "cisco_ios",
    "nxos": "cisco_nxos",
    "aos": "aruba_osswitch",
    "aoscx": "aruba_aoscx",
    "eos": "arista_eos",
}


def connect(device: Device):
    from netmiko import ConnectHandler

    if device.platform not in DRIVERS or device.role not in {
        "access",
        "core",
        "distribution",
        "leaf",
        "spine",
        "router",
    }:
        raise ValueError("endpoint is not eligible for switch access")

    return ConnectHandler(
        device_type=DRIVERS[device.platform],
        host=device.address,
        username=os.environ["DEVICE_USER"],
        password=os.environ["DEVICE_PASSWORD"],
        ssh_strict=True,
        alt_host_keys=True,
        alt_key_file=os.environ["KNOWN_HOSTS"],
        conn_timeout=10,
        auth_timeout=15,
        banner_timeout=15,
        allow_agent=False,
        use_keys=False,
    )


def field(pattern, text):
    found = set(re.findall(pattern, text, re.I | re.M))
    if len(found) != 1:
        raise ValueError("unrecognized or ambiguous device response")
    return found.pop()


def switch_facts(platform: str, info: str, hardware: str = "") -> Facts:
    if platform == "eos":
        return Facts(
            field(r"^Arista +(\S+)", info),
            field(r"^Serial number: +(\S+)", info),
            field(r"^Software image version: +(\S+)", info),
        )
    if platform == "ios":
        return Facts(
            field(r"^\s*Model Number\s*:\s*(\S+)", info),
            field(r"^\s*System Serial Number\s*:\s*(\S+)", info),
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


def read_switch(session, device, backup):
    command = {"aos": "show system", "aoscx": "show system"}.get(device.platform, "show version")
    info = session.send_command(command)
    extra = {"aos": "show modules", "nxos": "show inventory"}.get(device.platform)
    facts = switch_facts(device.platform, info, session.send_command(extra) if extra else "")
    if not backup:
        return facts, None
    config = session.send_command("show running-config", read_timeout=90)
    if not re.search(r"(?im)^hostname\s+\S+", config) or re.search(
        r"(?im)^(?:%|invalid input|access denied)|--more--", config
    ):
        raise ValueError("running configuration missing, paged or rejected")
    return facts, config.encode()


def collect(device: Device, *, backup: bool = False) -> tuple[Facts, bytes | None]:
    if device.platform == "panos":
        return panos.collect(device, backup)
    if device.platform == "ion":
        return ion.collect(device, backup)
    with connect(device) as session:
        return read_switch(session, device, backup)
