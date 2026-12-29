"""Look at every switch's newest backup: record its ports and VLANs, and what somebody changed on it by hand.

Nothing here changes what NetBox says, and no switch is touched. For a switch NetBox pushes to (tag netbox-managed) it also keeps
what both had when they were last the same, line by line (sections.settle). A push sends NetBox's value only where NetBox
changed it since then, so nobody's work on a switch is taken back. What differs is on NetOps > Changed on switches, until
somebody accepts it (proposals.py), changes it in NetBox, or changes it on the switch.

A switch is looked at when its backup or the standard changed, after a merge, and at least once a day. Also right before a
merge if its newest backup was not looked at yet: what both had the same must be known before NetBox's side moves on. What a
merge, or undoing one, changes in NetBox is seen by comparing what NetBox says before and after it, so with all that only follows
from what somebody edited.
"""

import logging
import time
import urllib.error
import urllib.request
from hashlib import sha256

from core.models import DataFile
from dcim.choices import DeviceStatusChoices
from dcim.models import Device
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from extras.models import ConfigContext, ConfigTemplate, CustomField
from ipam.models import VLAN

from . import preview, sections
from .models import SwitchPorts

BLOCKS = ["vlans", "interfaces"]
BUDGET = 120  # seconds per run; the rest follows in the next one
log = logging.getLogger("netops.follow")


def read_now(device):
    """Have the backup read this switch now instead of within the hour (oxidized/trigger.Caddyfile). What somebody changed on it is
    shown as soon as the new copy is here. Returns why it cannot be read, or "" when it was asked."""
    url = f"{settings.PLUGINS_CONFIG['netops_netbox']['backup_trigger']}/node/next/{device.name}.json"
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="POST"), timeout=20).close()
    except urllib.error.HTTPError:
        return "the backup does not know it. Is it active in NetBox, with a management address inside management_networks?"
    except (OSError, ValueError):
        return "the backup does not answer"
    return ""


class Unusable(ValueError):
    """A backup that cannot stand for the switch. Its text names no configuration line, so it may be shown."""


def _plain(value):
    """A port without VLAN 1 as its own VLAN: a switch does not show it there, so NetBox may leave it out."""
    return value | {"untagged": value["untagged"] if value["untagged"] != 1 else None}


def _in_netbox(port):
    return {
        "description": port.description,
        "enabled": port.enabled,
        "mode": port.mode or None,
        "untagged": port.untagged_vlan.vid if port.untagged_vlan else None,
        "tagged": sorted(vlan.vid for vlan in port.tagged_vlans.all()),
        "template": None if (name := port.custom_field_data.get("port_template")) == "plain" else name,
    }


def templates(device, context):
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


def matching(lines, known):
    """The port template with exactly these lines, or None."""
    return next((name for name in sorted(known) if lines and known[name] == lines), None)


@transaction.atomic
def _observe(device, file):
    context = device.get_config_context()
    standard = context.get("standard") or {}
    if set(BLOCKS) - set(standard.get("blocks", {})):
        return None
    text = file.data_as_string
    found = sections.parse(device.platform.slug, sections.owned(text, standard, BLOCKS))
    lines = sections.template_lines(text, standard)
    known = templates(device, context)
    ports = {
        name: _plain(value)
        | {"template": matching(lines.get(name), known), "lines": sorted(lines.get(name, ()))}
        for name, value in found["ports"].items()
    }
    vlans = {str(vid): name for vid, name in found["vlans"].items() if vid != 1}
    # Locked: a push, or somebody who decides, may write what both had the same at this moment.
    row = SwitchPorts.objects.select_for_update().filter(device=device).first() or SwitchPorts(
        device=device
    )
    if row.seen and not ports and row.seen.get("ports"):
        raise Unusable("no ports in this backup")
    previous = row.seen.get("ports", {})
    previous_vlans = row.seen.get("vlans", {})
    intent = {
        port.name: _in_netbox(port)
        for port in device.interfaces.filter(mgmt_only=False)
        .select_related("untagged_vlan")
        .prefetch_related("tagged_vlans")
    }
    wanted = {
        str(vid): name for vid, name in VLAN.objects.filter(site=device.site).values_list("vid", "name")
    }
    changed = sorted(
        name
        for name, port in ports.items()
        if previous.get(name) != port
        and (
            name not in intent
            or any(port[key] != value for key, value in intent[name].items())
            or previous.get(name, {}).get("lines", []) != port["lines"]
        )
    )
    different = sorted(
        vid
        for vid, name in vlans.items()
        if previous_vlans.get(vid) != name and wanted.get(vid) != name
    )
    row.seen = {
        "ports": ports,
        "vlans": vlans,
        "source": file.pk,
        "observed_file_hash": file.hash,
        "synced_at": file.last_updated.isoformat(),
    }
    row.save()
    if changed or different or previous.keys() - ports.keys() or previous_vlans.keys() - vlans.keys():
        return {
            "ports": changed,
            "vlans": different,
            "no_longer_seen": sorted(
                (previous.keys() - ports.keys()) | (previous_vlans.keys() - vlans.keys())
            ),
        }
    return None


def _key(note):
    return note["on"], *(note["switch"] or [None, *note["netbox"]])


def _has_the_push(row, device, text):
    """Whether this backup, by its time from before the last push told what the switch has, already has what it did: nothing in it
    differs from what both last had, except what the job saw too. Oxidized often reads the switch while the job still looks at
    it, and publishes nothing new until something changes."""
    intended, context = preview.rendered(device)
    standard, platform = context["standard"], device.platform.slug
    names = sections.compared(platform, standard, text)
    found = sections.compare(platform, standard, text, intended, row.agreed, names)["notes"]
    seen = {_key(note) for note in row.differences}
    return all(note["state"] == "netbox" or _key(note) in seen for note in found)


def dated(notes, before, about):
    """The notes with `since` and `by`: as in `before` for what was there already, else from `about` (preview.facts)."""
    known = {_key(note): {name: note[name] for name in ("since", "by")} for note in before}
    read = about.get("read")
    new = {"since": read.isoformat() if read else "", "by": about.get("by", [])}
    return [note | known.get(_key(note), new) for note in notes]


def _settle(row, device, text, about, send=()):
    """What `row` keeps about a switch NetBox pushes to, from its configuration and what NetBox says now."""
    intended, context = preview.rendered(device)
    standard, platform = context["standard"], device.platform.slug
    _finish(row, platform, standard, intended)
    if not row.agreed:
        about = {}  # nobody knows since when
    row.agreed = sections.settle(platform, standard, text, intended, row.agreed, send)
    names = sections.compared(platform, standard, text)
    found = sections.compare(platform, standard, text, intended, row.agreed, names)
    row.differences = dated(found["notes"], row.differences, about)


@transaction.atomic
def _compare(pk, text, about, digest):
    row = SwitchPorts.objects.select_for_update().filter(device=pk).first()
    if row is None:
        return
    device = Device.objects.get(
        pk=pk
    )  # again: which VLANs are its own depends on what was just seen on it
    if (
        device.platform.slug not in sections.HIER_OS
        or not device.tags.filter(slug=sections.MANAGED).exists()
    ):
        row.agreed, row.differences, row.under_way = "", [], {}
    elif preview.counting(row, about):
        return  # not looked at: it is tried again
    elif not preview.before_push(row, about) or _has_the_push(row, device, text):
        row.pushed = row.counting = None
        _settle(row, device, text, about)
    row.digest, row.problem = digest, ""
    row.save()


@transaction.atomic
def decide(device, send):
    """Somebody chose NetBox's value on these ports and VLANs of the device (sections.settle): keep that."""
    source = settings.PLUGINS_CONFIG["netops_netbox"]["observed_source"]
    row = SwitchPorts.objects.select_for_update().get(device=device)
    about = preview.facts(device, source)
    if preview.before_push(row, about):
        raise Unusable("the last backup is from before the last push: try again after the next one")
    text, _ = preview.observed(device, source)
    _settle(row, Device.objects.get(pk=device.pk), text, about, send)
    row.save()


def changed(devices):
    """What is known about those of `devices` whose ports or VLANs somebody changed by hand."""
    by_hand = Q(differences__contains=[{"state": "switch"}]) | Q(
        differences__contains=[{"state": "both"}]
    )
    rows = SwitchPorts.objects.filter(by_hand, device__in=devices).select_related("device__site")
    return rows.order_by("device__name", "device")


def awaiting(devices):
    """Those of `devices` that may wait for a push: NetBox says something they do not have, or nobody looked at them since NetBox,
    the standard or the last backup changed."""
    sent = Q(netops_ports__differences__contains=[{"state": "netbox"}]) | Q(
        netops_ports__differences__contains=[{"state": "both"}]
    )
    unknown = Q(netops_ports=None) | Q(netops_ports__digest="") | ~Q(netops_ports__problem="")
    unknown |= ~Q(netops_ports__under_way={})
    return devices.filter(sent | unknown).order_by("name")


def unread(devices):
    """Those of `devices` NetBox pushes to whose newest backup is of no use."""
    rows = SwitchPorts.objects.filter(device__in=devices, agreed__gt="").exclude(problem="")
    return rows.select_related("device").order_by("device__name")


def _stamp():
    """Changes with the standard: then every switch is looked at again."""
    files = DataFile.objects.filter(path__startswith="standards/").order_by("source_id", "path")
    contexts = ConfigContext.objects.order_by("pk").values_list("pk", "is_active", "last_updated")
    known = CustomField.objects.filter(name="port_template").exists()
    return sha256(
        repr((known, list(files.values_list("path", "hash")), list(contexts))).encode()
    ).hexdigest()


def run(only=None):
    """({device: ports and VLANs that are new or changed}, {device: why its backup was not looked at}).

    A device that fails keeps what is known about it, is tried again next run, and does not stop the others. `only`: the
    IDs of the devices to look at.
    """
    source = settings.PLUGINS_CONFIG["netops_netbox"]["observed_source"]
    # One with a merge that is not noted yet is looked at in any case: the worker may have ended right after it.
    seen = dict(SwitchPorts.objects.filter(under_way={}).values_list("device_id", "digest"))
    devices = {}
    for device in Device.objects.filter(platform__isnull=False):
        devices.setdefault(device.name, []).append(device)
    every = DataFile.objects.filter(source__name=source)
    files = every.filter(path__startswith="configs/")
    facts = dict(every.filter(path__startswith="facts/").values_list("path", "hash"))
    done, failed, start, stamp = {}, {}, time.monotonic(), _stamp()
    managed = set(Device.objects.filter(tags__slug=sections.MANAGED).values_list("pk", flat=True))
    for path, file_hash in files.values_list("path", "hash").order_by("path"):
        name = path.removeprefix("configs/").removesuffix(".cfg")
        if not (named := devices.get(name)):
            continue
        # A backup carries only a name. As in the device list, it belongs to the one active device that has it.
        if len(named) > 1:
            named = [d for d in named if d.status == DeviceStatusChoices.STATUS_ACTIVE]
            if len(named) != 1:
                failed[name] = "several devices have this name"
                continue
        device = named[0]
        if only is not None and device.pk not in only:
            continue
        about = facts.get(f"facts/{name}.yml")
        digest = sha256(
            f"look-v4 {file_hash} {about} {stamp} {device.pk in managed}".encode()
        ).hexdigest()
        if seen.get(device.pk) == digest:
            continue
        began = time.monotonic()
        try:
            if file := files.filter(path=path, hash=file_hash).first():
                read = preview.facts(device, source)
                # A copy from before the last push says what the switch had then. What NetBox says about it must not follow that.
                row = SwitchPorts.objects.filter(device=device).first()
                if preview.counting(row, read):
                    continue
                old = preview.before_push(row, read)
                if not old and (result := _observe(device, file)):
                    done[name] = result
                _compare(device.pk, file.data_as_string, read, digest)
        except Exception as error:
            if isinstance(error, Unusable):
                failed[name] = str(error)
            else:
                failed[name] = f"{type(error).__name__}, see the worker's log"
                log.exception("%s: backup not observed", name)
            SwitchPorts.objects.filter(device=device).update(problem=failed[name][:300])
            # Failures are tried again every run; they must not use up the time of the devices after them.
            start += time.monotonic() - began
        if time.monotonic() - start > BUDGET:
            break
    return done, failed


def _touched(branch):
    return {device.pk for device in preview.devices_changed(branch)}


def _pushed_to(ids):
    return SwitchPorts.objects.filter(device__in=ids, agreed__gt="").select_related("device__platform")


def _says(ids):
    """{switch: (standard, what NetBox says about it)}, of those NetBox pushes to."""
    found = {}
    for row in _pushed_to(ids):
        try:
            text, context = preview.rendered(row.device)
            found[row.pk] = context["standard"], text
        except Exception:
            log.exception("%s: what NetBox says about it is not known", row.device)
    return found


def _starting(sender, branch, signal, **kwargs):
    """Before NetBox says something else, what both have the same until now is noted, and what NetBox says. Nothing here stops a
    merge: without it a later push asks about a port instead of sending the change."""
    from netbox_branching.signals import pre_revert
    from netbox_branching.utilities import deactivate_branch

    try:
        with deactivate_branch():
            began = timezone.now().isoformat()
            run(ids := _touched(branch))
            for pk, (standard, text) in _says(ids).items():
                with transaction.atomic():
                    row = SwitchPorts.objects.select_for_update().get(pk=pk)
                    # What one before it left to note, so that the two are not taken for one.
                    _finish(row, row.device.platform.slug, standard, text)
                    row.under_way[str(branch.pk)] = {
                        "undo": signal is pre_revert,
                        "was": text,
                        "at": began,
                    }
                    row.save()
    except Exception:
        log.exception("branch %s: its switches were not looked at before", branch)


def _merged(sender, branch, **kwargs):
    _follow(branch, undo=False)


def _reverted(sender, branch, **kwargs):
    """NetBox has its old values again. Nobody approved them as a change to send: the switches keep what they have, and the
    difference is listed as one made there. What was pushed is changed back on the switch, or accepted and changed in NetBox."""
    _follow(branch, undo=True)


def _follow(branch, undo):
    """Note what NetBox says something else about since the merge, or since one was undone, and look at the switches again without
    waiting for the next round. It is done, so nothing here may make it look failed. If this process ends before it, the next
    look does the same (`_finish`)."""
    from core.choices import JobStatusChoices
    from netbox_branching.utilities import deactivate_branch

    from .jobs import SwitchChanges

    try:
        with deactivate_branch():
            now = _says(ids := _touched(branch))
        for row in _pushed_to(ids):
            try:
                _note(row, branch, *now[row.pk])
            except Exception:
                log.exception("%s: what branch %s changed about it is not known", row.device, branch)
                if undo or str(branch.pk) in row.accepted:
                    # Then as at the first look, for the whole switch: nothing that differs is sent.
                    SwitchPorts.objects.filter(pk=row.pk).update(agreed="", differences=[])
        SwitchPorts.objects.filter(device__in=ids).update(digest="")
        if not SwitchChanges.get_jobs().filter(status=JobStatusChoices.STATUS_PENDING).exists():
            SwitchChanges.enqueue()
    except Exception:
        log.exception("branch %s: its switches are looked at again within a day", branch)


@transaction.atomic
def _note(row, branch, standard, says):
    platform = row.device.platform.slug
    row = SwitchPorts.objects.select_for_update().get(pk=row.pk)
    if str(branch.pk) not in row.under_way:
        raise LookupError("what NetBox said before was not noted")
    _finish(row, platform, standard, says)
    row.save()


def _written(branch, since):
    """Whether a merge of the branch, or undoing one, was written since then. NetBox Branching notes each change in the same
    transaction; its status follows a moment later, and not at all when the worker is killed in between."""
    from netbox_branching.models import AppliedChange

    return AppliedChange.objects.filter(branch=branch, change__time__gte=since).exists()


def _finish(row, platform, standard, says):
    """Note what the merges, and undoings, that are done or under way changed about a switch. `says`: what NetBox says now."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.models import Branch

    for key, what in list(row.under_way.items()):
        branch, was = Branch.objects.filter(pk=key).first(), what["was"]
        # A dry run, or one that failed: NetBox has nothing of it, so it has not taken what somebody typed either.
        done = (
            branch is None
            or (branch.status == BranchStatusChoices.MERGED) != what["undo"]
            or branch.status in (BranchStatusChoices.MERGING, BranchStatusChoices.REVERTING)
            or _written(branch, what["at"])
        )
        if not done and branch.status != BranchStatusChoices.ARCHIVED:
            del row.under_way[key]
            continue
        if row.agreed and was != says:
            if what["undo"] or branch is None:
                merge = {"branch": None, "merged": timezone.now().isoformat()}
                row.agreed = sections.taken_back(platform, standard, row.agreed, was, says)
            else:
                merge = preview.merge_of(branch)
                if blocks := row.accepted.get(key):
                    row.agreed = sections.accepted(platform, standard, row.agreed, blocks)
                lines = {name: port["lines"] for name, port in row.seen.get("ports", {}).items()}
                row.agreed = sections.first_template(row.agreed, was, says, lines)
            # What an earlier merge changed and nobody has pushed yet goes out with this one: a plan names both.
            pending = sections.waits(standard, row.agreed, was)
            for head in sections.differing(standard, was, says):
                last = row.merges.get(head)
                more = [*last.get("also", []), last | {"also": []}] if last and last["branch"] else []
                row.merges[head] = merge | (
                    {"also": more} if head in pending and merge["branch"] else {}
                )
        if branch and branch.status in (BranchStatusChoices.MERGING, BranchStatusChoices.REVERTING):
            what["was"] = says  # the rest is still to come
        else:
            row.digest = ""  # what differs now is listed at the next look
            del row.under_way[key]


@transaction.atomic
def finish(device):
    """For whoever needs to know what a push would send now: nothing of a merge is left to note."""
    row = SwitchPorts.objects.select_for_update().filter(device=device).first()
    if row and row.under_way:
        text, context = preview.rendered(device)
        _finish(row, device.platform.slug, context["standard"], text)
        row.save()


@transaction.atomic
def took_over(device, branch, blocks):
    """Somebody accepts what the switch has, and that is no order. `blocks`: {first line: [what the branch said about it before,
    what it says now]} (sections.rendered_blocks)."""
    from netbox_branching.models import Branch

    row = SwitchPorts.objects.select_for_update().get(device=device)
    there = set(map(str, Branch.objects.filter(pk__in=row.accepted).values_list("pk", flat=True)))
    row.accepted = {key: said for key, said in row.accepted.items() if key in there}
    known = row.accepted.setdefault(str(branch.pk), {})
    for head, (before, now) in blocks.items():
        known[head] = [known[head][0] if head in known else before, now]
    row.save(update_fields=["accepted"])


def connect():
    from netbox_branching import signals

    signals.pre_merge.connect(_starting, dispatch_uid="netops_follow_merging")
    signals.pre_revert.connect(_starting, dispatch_uid="netops_follow_reverting")
    signals.post_merge.connect(_merged, dispatch_uid="netops_follow_merged")
    signals.post_revert.connect(_reverted, dispatch_uid="netops_follow_reverted")
