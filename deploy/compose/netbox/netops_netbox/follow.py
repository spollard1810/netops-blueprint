"""NetBox follows the switches: what somebody changed on a switch by hand (ports, VLANs) is taken over here. A port whose
802.1X, voice and spanning-tree lines are exactly those of a port template (standards/ports/) gets that template.

The network existed before NetBox, and people keep using the command line. So for every port three states are compared:
what the switch had when it was last looked at, what it has now, and what NetBox has.

  switch unchanged                       nothing to do; when NetBox differs, somebody merged a change that waits for its push
  switch changed, NetBox did not         NetBox takes it over
  both changed                           NetBox keeps its value and the job says so: a person decides
  never looked at before                 an empty port takes everything; one with values keeps them and is named

Source: the configuration Oxidized read last (data source "Observed state"), so no switch is contacted. Every change is in
NetBox's change log under USER_NAME, with the person the switch named (netops.observed). VLANs belong to the site: a new one
is added with the tag found-on-switch, so that no push gives it to the site's other switches. None is ever removed.
"""

import time
import uuid
from hashlib import sha256

import yaml
from core.choices import ObjectChangeActionChoices
from core.models import DataFile
from dcim.models import Device
from django.conf import settings
from django.db import transaction
from extras.models import ConfigTemplate, CustomField, Tag
from ipam.models import VLAN

from . import guard, sections
from .models import SwitchPorts

USER_NAME = "switch-sync"
BLOCKS = ["vlans", "interfaces"]
EMPTY = {
    "description": "",
    "enabled": True,
    "mode": None,
    "untagged": None,
    "tagged": [],
    "template": None,
}
BUDGET = 120  # seconds per run; the rest follows in the next one


def _plain(value):
    """A port without VLAN 1, which every switch has and nobody documents."""
    return value | {
        "untagged": value["untagged"] if value["untagged"] != 1 else None,
        "tagged": sorted(set(value["tagged"]) - {1}),
    }


def _in_netbox(port):
    return {
        "description": port.description,
        "enabled": port.enabled,
        "mode": port.mode or None,
        "untagged": port.untagged_vlan.vid if port.untagged_vlan else None,
        "tagged": sorted(vlan.vid for vlan in port.tagged_vlans.all()),
        "template": None if (name := port.custom_field_data.get("port_template")) == "plain" else name,
    }


def _templates(device, context):
    """{name: its lines} of the port templates for the device's platform; {} before the field exists in NetBox."""
    root = device.get_config_template()
    if root is None or not CustomField.objects.filter(name="port_template").exists():
        return {}
    folder, found = f"standards/ports/{device.platform.slug}/", {}
    for path in DataFile.objects.filter(source=root.data_source, path__startswith=folder).values_list(
        "path", flat=True
    ):
        one = ConfigTemplate(
            data_source=root.data_source,
            data_file=root.data_file,
            template_code=f"{{% include '{path}' %}}",
        )
        lines = one.render(context | {"device": device, "for_push": True}).splitlines()
        if lines := {line.strip() for line in lines if line.strip()}:
            found[path.removeprefix(folder).removesuffix(".j2")] = lines
    return found


def _template(lines, templates):
    """The port template with exactly these lines, or None."""
    return next((name for name in sorted(templates) if lines and templates[name] == lines), None)


def _log(item, action, request):
    change = item.to_objectchange(action)
    change.user_name = USER_NAME
    change.request_id, change.message = request
    change.save()


def _found(site, vid, name, request):
    """A new VLAN of the site that stays with the switches that have it (sections.site_vlans)."""
    vlan = VLAN.objects.create(site=site, vid=vid, name=name)
    vlan.tags.add(Tag.objects.get_or_create(slug=sections.FOUND, defaults={"name": sections.FOUND})[0])
    _log(vlan, ObjectChangeActionChoices.ACTION_CREATE, request)
    return vlan


def _vlans(device, now, before, request):
    """{vid: VLAN} of the site, with those this switch has gained since."""
    known = {vlan.vid: vlan for vlan in VLAN.objects.filter(site=device.site)}
    for vid, name in now.items():
        old = before.get(str(vid))
        if vid == 1 or old == name:
            continue
        if vid not in known:
            known[vid] = _found(device.site, vid, name, request)
        elif old and known[vid].name == old:
            known[vid].snapshot()
            known[vid].name = name
            known[vid].save()
            _log(known[vid], ObjectChangeActionChoices.ACTION_UPDATE, request)
    return known


@transaction.atomic
def one(device, text, digest, by=()):
    """{"taken": [port], "kept": [port]} for one switch, or None when its platform has no standard."""
    context = device.get_config_context()
    standard = context.get("standard") or {}
    if set(BLOCKS) - set(standard.get("blocks", {})):
        return None
    row = SwitchPorts.objects.filter(device=device).first() or SwitchPorts(device=device)
    found = sections.parse(sections.owned(text, standard, BLOCKS))
    before = row.seen.get("ports", {})
    lines = sections.template_lines(text, standard)
    request = uuid.uuid4(), "Changed on the switch" + (f" by {', '.join(by)}" if by else "")
    after, taken, kept, absent = {}, [], [], False
    ports = {
        port.name: port
        for port in device.interfaces.select_related("untagged_vlan").prefetch_related("tagged_vlans")
    }
    token = guard.following.set(True)
    try:
        vlans = _vlans(device, found["vlans"], row.seen.get("vlans", {}), request)
        templates = _templates(device, context)
        for name, value in found["ports"].items():
            port, last = ports.get(name), dict(before.get(name) or {})
            # The template's own text may have changed since; that says nothing about the port.
            seen, now_seen = last.pop("lines", None), sorted(lines.get(name, ()))
            template = _template(lines.get(name), templates)
            if template is None and last and seen == now_seen:
                template = last["template"]
            now = _plain(value) | {"template": template}
            if port is None:
                absent = True  # the job `hardware` adds it; looked at again then
                continue
            if port.mgmt_only:
                continue
            after[name] = now | {"lines": now_seen}
            here = _in_netbox(port)
            if last == now or here == now:
                continue
            if here != (EMPTY | last):
                kept.append(name)
                continue
            port.snapshot()
            port.description, port.enabled, port.mode = (
                now["description"][:200],
                now["enabled"],
                now["mode"],
            )
            if here["template"] != now["template"]:
                port.custom_field_data["port_template"] = now["template"]
            port.untagged_vlan = _vlan(device, vlans, now["untagged"], request)
            port.save()
            port.tagged_vlans.set([_vlan(device, vlans, vid, request) for vid in now["tagged"]])
            _log(port, ObjectChangeActionChoices.ACTION_UPDATE, request)
            taken.append(name)
    finally:
        guard.following.reset(token)
    row.seen = {"ports": after, "vlans": {str(vid): name for vid, name in found["vlans"].items()}}
    row.digest = "" if absent else digest
    row.save()
    return {"taken": taken, "kept": kept}


def _vlan(device, vlans, vid, request):
    """The site's VLAN, also one a port uses that the switch does not define."""
    if vid is None:
        return None
    if vid not in vlans:
        vlans[vid] = _found(device.site, vid, f"VLAN{vid:04d}", request)
    return vlans[vid]


def _stamp():
    """Changes with the port templates: then every switch is looked at again."""
    files = DataFile.objects.filter(path__startswith="standards/ports/").order_by("source_id", "path")
    known = CustomField.objects.filter(name="port_template").exists()
    return sha256(repr((known, list(files.values_list("path", "hash")))).encode()).hexdigest()


def run():
    """{device name: result of `one`} for every switch whose configuration changed since it was last looked at."""
    source = settings.PLUGINS_CONFIG["netops_netbox"]["observed_source"]
    seen = dict(SwitchPorts.objects.values_list("device_id", "digest"))
    devices = {device.name: device for device in Device.objects.filter(platform__isnull=False)}
    every = DataFile.objects.filter(source__name=source)
    files = every.filter(path__startswith="configs/")
    done, start, stamp = {}, time.monotonic(), _stamp()
    for path, digest in files.values_list("path", "hash").order_by("path"):
        device = devices.get(path.removeprefix("configs/").removesuffix(".cfg"))
        digest = sha256(f"{digest} {stamp}".encode()).hexdigest()
        if device is None or seen.get(device.pk) == digest:
            continue
        text = files.get(path=path).data_as_string
        facts = every.filter(path=f"facts/{device.name}.yml").first()
        by = (yaml.safe_load(facts.data_as_string) or {}).get("changed_by", ()) if facts else ()
        if (result := one(device, text, digest, by)) and (result["taken"] or result["kept"]):
            done[device.name] = result
        if time.monotonic() - start > BUDGET:
            break
    return done
