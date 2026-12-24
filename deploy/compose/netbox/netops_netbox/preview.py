"""Branch preview: the lines a push would send, computed inside NetBox without touching a switch.

Renders a device from the active branch (or main), compares it with the switch's last observed configuration
(data source "Observed state", configs/<device>.cfg, written by Oxidized) and runs the same code as the push job
(sections.py, copied from apps/automation/netops/sections.py at image build). The push itself re-reads the live
switch; this preview can lag it by up to one Oxidized fetch.
"""

from dcim.models import Device, Interface
from ipam.models import VLAN

from netops_inventory import onboard

from . import device_list, sections


def rendered(device):
    """What the device's config template renders right now (in the active branch, if any)."""
    template = device.get_config_template()
    if template is None:
        raise ValueError(f"{device}: no config template")
    context = device.get_config_context()
    context["device"] = device
    return template.render(context=context), context


def observed(device, source):
    from core.models import DataFile

    found = DataFile.objects.filter(source__name=source, path=f"configs/{device.name}.cfg").first()
    if found is None:
        raise ValueError(f"{device}: no configs/{device.name}.cfg in data source {source!r} yet")
    return found.data_as_string, found.last_updated


def preview(device, source):
    """{device, changes text, rollback text, observed time} or {device, error}."""
    try:
        if device.platform is None:
            raise ValueError(f"{device}: no platform")
        intended, context = rendered(device)
        standard = context.get("standard")
        if not standard or not standard.get("push"):
            raise ValueError(f"{device}: its standard pushes nothing")
        running, seen = observed(device, source)
        address = device.primary_ip4 or device.primary_ip6
        plan = sections.plan(
            *(device.platform.slug, standard, running, intended),
            address=str(address.address.ip) if address else None,
            uplinks=device_list.uplinks([device.pk]).get(device.pk, ()),
            exception=onboard.cloudvision_exception(device_list.SETTINGS, device.name),
        )
    except ValueError as error:
        return {"device": device, "error": str(error)}
    return {
        "device": device,
        "observed": seen,
        "send": sections.render(plan["changes"]),
        "rollback": sections.render(plan["rollback"]),
    }


def devices_changed(branch):
    """Devices whose pushed sections a branch can change: devices of changed interfaces, and every device at the
    site of a changed VLAN."""
    from netbox_branching.models import ChangeDiff

    devices, sites = set(), set()
    for diff in ChangeDiff.objects.filter(branch=branch):
        model = diff.object_type.model_class()
        if model is Device:
            devices.add(diff.object_id)
        for data in (diff.original or {}, diff.modified or {}):
            if model is Interface and data.get("device"):
                devices.add(data["device"])
            elif model is VLAN and data.get("site"):
                sites.add(data["site"])
    query = Device.objects.filter(pk__in=devices) | Device.objects.filter(site_id__in=sites)
    return list(query.distinct().order_by("name"))
