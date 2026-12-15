"""Bounded reads for one approved management address or ION controller element."""

import json
import os
import re
from ipaddress import ip_address

from defusedxml import ElementTree

from netops_inventory.model import Device, Facts
from netops_inventory.source import endpoint, request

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


def panos(device, backup):
    address = device.address if ip_address(device.address).version == 4 else f"[{device.address}]"

    def api(**data):
        result = request(
            "POST",
            f"https://{address}/api/",
            headers={"X-PAN-KEY": os.environ["PANOS_API_KEY"]},
            data=data,
        )
        root = ElementTree.fromstring(result.content)
        if root.get("status") != "success":
            raise ValueError("PAN-OS rejected operation")
        return root

    system = api(type="op", cmd="<show><system><info></info></system></show>").find("./result/system")
    if system is None:
        raise ValueError("no system information")
    facts = Facts(*(system.findtext(k) for k in ("model", "serial", "sw-version")))
    if not backup:
        return facts, None
    config = api(type="config", action="show", xpath="/config").find("./result/config")
    if config is None or not len(config):
        raise ValueError("empty PAN-OS configuration")
    from xml.etree.ElementTree import tostring

    return facts, tostring(config, encoding="utf-8")


def ion(device, backup):
    def get(path):
        return request(
            "GET",
            endpoint("ION_URL") + "/sdwan/" + path,
            headers={"Authorization": "Bearer " + os.environ["ION_TOKEN"]},
        ).json()

    element = get("v3.2/api/elements/" + device.element_id)
    site_id = str(element["site_id"])
    if str(element["id"]) != device.element_id or not site_id.isdecimal():
        raise ValueError("unexpected ION identity")
    ports = get(f"v4.21/api/sites/{site_id}/elements/{device.element_id}/interfaces")
    if ports.get("next_query") or ports.get("count", len(ports["items"])) > len(ports["items"]):
        raise ValueError("partial ION interface response")
    facts = Facts(
        element["model"],
        element["serial_number"],
        element["software_version"],
        tuple(p["name"] for p in ports["items"]),
    )
    snapshot = (
        json.dumps({"element": element, "interfaces": ports["items"]}, sort_keys=True).encode()
        if backup
        else None
    )
    return facts, snapshot


def collect(device: Device, *, backup: bool = False) -> tuple[Facts, bytes | None]:
    if device.platform == "panos":
        return panos(device, backup)
    if device.platform == "ion":
        return ion(device, backup)
    with connect(device) as session:
        return read_switch(session, device, backup)
