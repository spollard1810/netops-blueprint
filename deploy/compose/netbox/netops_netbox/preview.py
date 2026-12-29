"""Branch preview: the lines a push would send, computed inside NetBox without touching a switch.

Renders a device from the active branch (or main), compares it with the switch's last observed configuration
(data source "Observed state", configs/<device>.cfg, written by Oxidized) and runs the same code as the push job
(sections.py, copied from apps/automation/netops/sections.py at image build). The push itself re-reads the live
switch; this preview can lag it by up to one Oxidized fetch.
"""

from datetime import datetime, timedelta

import yaml
from dcim.choices import DeviceStatusChoices
from dcim.models import Device, Interface
from django.db.models import Q
from django.utils import timezone
from extras.models import ConfigContext, ConfigTemplate
from ipam.models import VLAN

from . import device_list, sections
from .models import SwitchPorts


def rendered(device):
    """What the device's config template renders right now, in the active branch if there is one. The standard is always the one
    on main, as for a push: a branch has a copy of it that is as old as the branch."""
    from netbox_branching.contextvars import active_branch

    template = device.get_config_template()
    if template is None:
        raise ValueError(f"{device}: no config template")
    if template.name != sections.TEMPLATE:
        raise ValueError(
            f"{device}: it, its role or its platform has the config template {template}. A push takes only {sections.TEMPLATE}"
        )
    if active_branch.get() is None:
        context = device.get_config_context()
    else:
        # The device with its site and role as the branch has them, the values and the template from main.
        contexts, templates = (
            kind.objects.using("default") for kind in (ConfigContext, ConfigTemplate)
        )
        template = templates.filter(pk=template.pk).first() or template
        device.config_context_data = contexts.get_for_object(device, aggregate_data=True)
        context = device.render_config_context()
    context |= {"device": device, "for_push": True}
    try:
        return template.render(context=context), context
    except Exception as error:  # a template raises whatever it runs into
        raise ValueError(
            f"{device}: its configuration standard has a mistake, {type(error).__name__}: {error}"
        ) from error


def _shares_its_name(device):
    """A backup carries only a name. As in the device list, it belongs to the one active device that has it."""
    active = DeviceStatusChoices.STATUS_ACTIVE
    others = Device.objects.filter(name=device.name, platform__isnull=False).exclude(pk=device.pk)
    return others.exists() and (device.status != active or others.filter(status=active).exists())


def observed(device, source):
    from core.models import DataFile

    if _shares_its_name(device):
        raise ValueError(
            f"{device}: another device has this name too, so nobody knows whose backup it is"
        )
    found = DataFile.objects.filter(source__name=source, path=f"configs/{device.name}.cfg").first()
    if found is None:
        raise ValueError(f"{device}: no configs/{device.name}.cfg in data source {source!r} yet")
    return found.data_as_string, found.last_updated


def facts(device, source):
    """{read: when Oxidized read that configuration, None if the copy does not say; by: [who had changed it, as far as the
    switch said so]; serial: of the switch it came from}"""
    from core.models import DataFile

    found = DataFile.objects.filter(source__name=source, path=f"facts/{device.name}.yml").first()
    about = yaml.safe_load(found.data_as_string) if found else None
    about = about if isinstance(about, dict) else {}
    read = about.get("read")
    return {
        "read": datetime.fromisoformat(read) if isinstance(read, str) else None,
        "by": [str(name) for name in about.get("changed_by") or []],
        "serial": str(about.get("serial") or ""),
    }


def counting(row, about):
    """True when the backup is from while a job changed the switch and the switch counted down (netops.intent): what it has then can be
    gone a moment later. If no newer copy came long after that, nothing changed since, for every switch is read each hour."""
    until = row and row.counting
    if not until or timezone.now() > until + timedelta(minutes=90):
        return False
    return not (about["read"] and about["read"] > until)


def before_push(row, about):
    """True when the backup is from before the end of the last push: what that push changed looks changed back in it."""
    if counting(row, about):
        return True
    return bool(row and row.pushed and not (about["read"] and about["read"] > row.pushed))


def _agreed(row, platform, standard, running, intended, merged, branch):
    """What the switch and NetBox had when they were last the same, as the job would find it. `merged`: what main says. `branch`: as
    after its merge, which makes what somebody accepted in it no order."""
    if row is None or not row.agreed:
        # No baseline is merged yet: as the first look after that merge will see it.
        return sections.settle(platform, standard, running, intended, "")
    # Without a digest NetBox changed since the last look, and the next one is only minutes away.
    agreed = row.agreed
    if not row.digest:
        agreed = sections.settle(platform, standard, running, merged, agreed)
    if branch and (blocks := row.accepted.get(str(branch.pk))):
        agreed = sections.accepted(platform, standard, agreed, blocks)
    return agreed


def on_main(device):
    """What NetBox says about the device without the active branch, "" when that is nothing."""
    from netbox_branching.utilities import deactivate_branch

    with deactivate_branch():
        there = Device.objects.filter(pk=device.pk).first()
        try:
            return rendered(there)[0] if there else ""
        except ValueError:
            return ""


def preview(device, source):
    """{device, observed: when that configuration last changed, rows: the configuration with the changes marked, send, rollback,
    know: what the lines do not say by themselves, left: what was changed on the switch and stays, in words, waiting: what a
    push for the active branch leaves out, older: a push came after that backup}, or {device, error} and what it got before
    that. For a branch the lines are all that follow from it, also on ports nobody edited in it."""
    from netbox_branching.contextvars import active_branch
    from netbox_branching.utilities import deactivate_branch

    found = {"device": device, "know": []}
    try:
        if device.platform is None:
            raise ValueError(f"{device}: no platform")
        intended, context = rendered(device)
        standard = context.get("standard")
        if not standard or not standard.get("push"):
            raise ValueError(f"{device}: its standard pushes nothing")
        running, found["observed"] = observed(device, source)
        row = SwitchPorts.objects.filter(device=device).first()
        if row and row.under_way:
            from . import follow

            with deactivate_branch():
                follow.finish(Device.objects.get(pk=device.pk))
            row.refresh_from_db()
        found["older"] = before_push(row, facts(device, source))
        merged, scope, since = intended, None, set()
        if (branch := active_branch.get()) is not None:
            merged = on_main(device)
            since = _changed_since(row, branch)  # there the branch only has an older copy
            scope = heads(branch, device) | (sections.differing(standard, merged, intended) - since)
            if since:
                found["know"].append(
                    f"changed in NetBox since this branch got its copy: {', '.join(sorted(since))}. Sync the branch: what "
                    "follows from both together shows only then"
                )
        what = (
            *(device.platform.slug, standard, running, intended),
            _agreed(row, device.platform.slug, standard, running, intended, merged, branch),
        )
        both = sections.compare(*what, scope=scope)
        found["rows"] = sections.highlight(
            running, standard, sections.text(both["target"]), both["ports"]
        )
        if not found["older"]:
            found["left"] = [
                sections.in_words(note) for note in both["notes"] if note["state"] == "switch"
            ]
        found["waiting"] = [head for head in both["waiting"] if head not in since]
        address = device.primary_ip4 or device.primary_ip6
        plan = sections.plan(
            *what,
            address=str(address.address.ip) if address else None,
            uplinks=device_list.uplinks([device.pk]).get(device.pk, ()),
            ap_ports=device_list.uplinks([device.pk], to_ap=True).get(device.pk, ()),
            scope=scope,
        )
    except ValueError as error:
        return found | {"error": str(error)}
    return found | {
        "send": sections.render(plan["changes"]),
        "rollback": sections.render(plan["rollback"]),
        "know": found["know"] + plan["know"],
    }


def _first_lines(diff, device):
    """First lines of the ports and VLANs of `device` that one change of a branch is about."""
    model = diff.object_type.model_class()
    sides = [data for data in (diff.original, diff.modified) if data]
    if model is Interface:
        return {f"interface {data['name']}" for data in sides if data["device"] == device.pk}
    if model is VLAN:
        return {f"vlan {data['vid']}" for data in sides if data.get("site") == device.site_id}
    return set()


def merge_of(branch):
    """A merge as a plan names it."""
    return {
        "branch": branch.pk,
        "name": branch.name,
        "merged": (branch.merged_time or timezone.now()).isoformat(),
        "by": branch.merged_by.username if branch.merged_by else "",
    }


def _merges(row):
    """{first line of a port or VLAN: the merge, or the undoing of one, that changed it last}, as follow.py noted it: also those
    that only follow from what somebody edited, such as the ports of a VLAN that got another number."""
    return row.merges if row else {}


def _changed_since(row, branch):
    """What main says something else about since the branch got its copy, so not because of the branch."""
    copied = (branch.last_sync or branch.created).isoformat()
    return {head for head, merge in _merges(row).items() if merge["merged"] > copied}


def approved(device):
    """{first line of a port or VLAN: {branch, name, merged, by}}: the newest merge that changed it in NetBox."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.models import ChangeDiff

    found, pk, site = {}, device.pk, device.site_id
    diffs = ChangeDiff.objects.filter(
        Q(object_type__app_label="dcim", object_type__model="interface")
        & (Q(original__device=pk) | Q(modified__device=pk))
        | Q(object_type__app_label="ipam", object_type__model="vlan")
        & (Q(original__site=site) | Q(modified__site=site)),
        branch__status__in=(BranchStatusChoices.MERGED, BranchStatusChoices.ARCHIVED),
        branch__merged_time__isnull=False,
    )
    diffs = diffs.select_related("object_type", "branch__merged_by")
    for diff in diffs.order_by("branch__merged_time", "branch"):
        found |= dict.fromkeys(_first_lines(diff, device), merge_of(diff.branch))
    for head, merge in _merges(SwitchPorts.objects.filter(device=device).first()).items():
        if merge["branch"] and merge["merged"] >= found.get(head, merge)["merged"]:
            found[head] = merge

    def short(merge):
        also = {"also": list(map(short, merge["also"]))} if merge.get("also") else {}
        return (
            {key: merge[key] for key in ("branch", "name", "by")}
            | {"merged": f"{merge['merged'][:19]}+00:00"}
            | also
        )

    return {head: short(merge) for head, merge in found.items()}


def heads(branch, device):
    """First lines of the ports and VLANs of `device` that a branch changes, and once it is merged also of those that follow from
    it: what a push for that branch may touch."""
    from netbox_branching.models import ChangeDiff

    found = set()
    for diff in ChangeDiff.objects.filter(branch=branch).select_related("object_type"):
        found |= _first_lines(diff, device)
    merges = _merges(SwitchPorts.objects.filter(device=device).first())
    return found | {head for head, merge in merges.items() if merge["branch"] == branch.pk}


def devices_changed(branch):
    """Devices whose pushed sections a branch can change: devices of changed interfaces, every device at the site of a changed
    VLAN, and those with a port in it when it has no site."""
    from netbox_branching.models import ChangeDiff

    devices, sites, vlans = set(), set(), set()
    for diff in ChangeDiff.objects.filter(branch=branch).select_related("object_type"):
        model = diff.object_type.model_class()
        if model is Device:
            devices.add(diff.object_id)
        for data in (diff.original, diff.modified):
            if data and model is Interface:
                devices.add(data["device"])
            elif data and model is VLAN:
                sites.add(data.get("site"))
                vlans |= set() if data.get("site") else {diff.object_id}
    if vlans:
        inside = Interface.objects.filter(Q(untagged_vlan__in=vlans) | Q(tagged_vlans__in=vlans))
        devices |= set(inside.values_list("device", flat=True))
    query = Device.objects.filter(Q(pk__in=devices) | Q(site__in=sites - {None}))
    return list(query.order_by("name"))
