"""The device list for jobs, Netdisco discovery and Oxidized: NetBox's active devices inside management_networks.

Written by the worker to a volume the runner and Oxidized mount read-only, so none of them needs a NetBox login. The
rules are in netops_inventory.listing; the networks in inventory/onboarding.yml.
"""

import json
import os
from pathlib import Path

from dcim.models import Device, Interface

from netops_inventory import listing, onboard

FILE = Path(os.getenv("NETOPS_DEVICES", "/srv/inventory/devices.yml"))
SETTINGS = Path(os.getenv("NETOPS_ONBOARDING", "/srv/settings/onboarding.yml"))


def uplinks(devices=None):
    """{device id: ports whose cable is documented in NetBox and ends on another network device}: a MAC seen there is
    passing through, and a push must not cut it."""
    links = {}
    cabled = Interface.objects.filter(cable__isnull=False, device__platform__isnull=False)
    for interface in cabled if devices is None else cabled.filter(device__in=devices):
        if any(
            isinstance(p, Interface) and p.device.platform_id for p in interface.connected_endpoints
        ):
            links.setdefault(interface.device_id, set()).add(interface.name)
    return links


def rows():
    links = uplinks()
    devices = Device.objects.filter(platform__isnull=False).select_related(
        "platform", "site", "role", "device_type", "primary_ip4", "primary_ip6"
    )
    for device in devices:
        ip = device.primary_ip4 or device.primary_ip6
        yield {
            "id": device.pk,
            "name": device.name,
            "status": device.status,
            "address": str(ip.address.ip) if ip else None,
            "platform": device.platform.slug,
            "site": device.site.slug,
            "role": device.role.slug,
            "model": device.device_type.model,
            "source": device.custom_field_data.get("orion_key"),
            "element_id": device.custom_field_data.get("ion_element"),
            "transit_ports": links.get(device.pk, set()),
        }


def write():
    """(number of devices, {name: why it is left out}, whether the file changed)"""
    devices, left_out = listing.build(rows(), onboard.networks(SETTINGS))
    head = "# Written by NetBox (netops_netbox/device_list.py). Do not edit: change the device in NetBox.\n"
    # One device per line; JSON is valid YAML.
    text = head + "[\n" + ",\n".join(json.dumps(device) for device in devices) + "\n]\n"
    if FILE.exists() and FILE.read_text(encoding="utf-8") == text:
        return len(devices), left_out, False
    new = FILE.with_suffix(".new")
    new.write_text(text, encoding="utf-8")
    new.chmod(0o644)
    new.replace(FILE)
    return len(devices), left_out, True
