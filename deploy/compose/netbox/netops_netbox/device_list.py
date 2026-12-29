"""The device list for jobs, Netdisco discovery and Oxidized: NetBox's active devices inside management_networks.

Written by the worker to a volume the runner and Oxidized mount read-only, so none of them needs a NetBox login. The
rules are in netops_inventory.listing; the networks in inventory/onboarding.yml.
"""

import json
import os
from pathlib import Path

from dcim.models import Device, Interface
from dcim.utils import decompile_path_node
from django.contrib.contenttypes.models import ContentType

from netops_inventory import listing, onboard

FILE = Path(os.getenv("NETOPS_DEVICES", "/srv/inventory/devices.yml"))
SETTINGS = Path(os.getenv("NETOPS_ONBOARDING", "/srv/settings/onboarding.yml"))


def _links(devices=None):
    """({device id: ports whose cable ends on a network device}, {device id: those whose cable ends on an access point}).
    Two queries for all of them, not some for every cable: this runs every three minutes, for the whole network."""
    cabled = Interface.objects.filter(
        cable__isnull=False, device__platform__isnull=False, _path__is_complete=True
    )
    if devices is not None:
        cabled = cabled.filter(device__in=devices)
    port, ends = ContentType.objects.get_for_model(Interface).pk, {}
    for device, name, path in cabled.values_list("device_id", "name", "_path__path"):
        nodes = map(decompile_path_node, path[-1])
        ends[device, name] = {number for kind, number in nodes if kind == port}
    there = Interface.objects.filter(pk__in=set().union(*ends.values()))
    there = {
        pk: found for pk, *found in there.values_list("pk", "device__platform", "device__role__slug")
    }
    links, to_ap = {}, {}
    for (device, name), numbers in ends.items():
        far = [there[number] for number in numbers if number in there]
        if any(platform for platform, _ in far):
            links.setdefault(device, set()).add(name)
        if any(role == "ap" for _, role in far):
            to_ap.setdefault(device, set()).add(name)
    return links, to_ap


def uplinks(devices=None, to_ap=False):
    """{device id: ports whose cable is documented in NetBox and ends on another network device}: a MAC seen there is
    passing through, and a push must not cut it. `to_ap`: those that end on an access point, which no switch is reached
    through (one of a mesh can have a switch behind it: it has another role)."""
    return _links(devices)[to_ap]


def rows():
    links, to_ap = _links()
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
            "ap_ports": to_ap.get(device.pk, set()),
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
