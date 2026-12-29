"""The state of every switch, from pre_config to netops_managed, in the custom field `netops_state` (rules:
netops_inventory.states). A switch that comes in from SolarWinds starts as pre_config and moves on by itself once it answers.

Only this writes the field. It reads what Netdisco and Oxidized found, contacts no switch and decides nothing: which switch
may be contacted is device_list.py, which may be pushed to is the merged baseline.
"""

import os
import re
from collections import Counter
from datetime import datetime
from importlib import import_module

from core.models import DataFile
from dcim.models import Device
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from extras.models import CustomField

from netops_inventory import listing, onboard, states
from netops_inventory.model import PLATFORMS, SWITCH_ROLES

from . import device_list, sections

READ = re.compile(r"^read: ['\"]?([^'\"\s]+)", re.M)


def switches(devices=None):
    """Those that go through these states: active ones on a platform the platform reads as a switch."""
    devices = Device.objects.all() if devices is None else devices
    return devices.filter(
        status="active",
        platform__slug__in=[key for key, platform in PLATFORMS.items() if platform.switch],
        role__slug__in=SWITCH_ROLES,
    )


def followed(devices=None):
    """Those with a state of their own. The other members of a stack are read through its master."""
    return switches(devices).exclude(
        Q(virtual_chassis__isnull=False, primary_ip4=None, primary_ip6=None)
        & (Q(virtual_chassis__master=None) | ~Q(virtual_chassis__master=F("pk")))
    )


def labels():
    """{state: what the field in NetBox calls it}; {} while NetBox does not have the field yet."""
    field = CustomField.objects.filter(name=states.FIELD).select_related("choice_set").first()
    return dict(field.choice_set.choices) if field and field.choice_set else {}


def _key(pk):
    return f"netops-state-{pk}"


def evidence(pk):
    """{snmp, backup: when it last answered, why: it may not be contacted}, as the last run found it; {} before the first."""
    return cache.get(_key(pk)) or {}


def _answers():
    """{address of a switch: when it last answered over SNMP}; None where Netdisco is not used."""
    if not os.getenv("NETDISCO_DSN"):
        return None
    rows = import_module("connectors.netdisco.connector").answered()
    return {row["address"]: row["answered"] for row in rows if row["answered"]}


def _backups():
    """{device name: when its configuration was last read}"""
    source = settings.PLUGINS_CONFIG["netops_netbox"]["observed_source"]
    files = DataFile.objects.filter(
        source__name=source, path__startswith="facts/", path__endswith=".yml"
    )
    found = {}
    for path, data in files.values_list("path", "data").iterator():
        if when := READ.search(bytes(data).decode(errors="replace")):
            try:
                read = datetime.fromisoformat(when[1])
            except ValueError:
                continue
            if read.tzinfo:
                found[path.removeprefix("facts/").removesuffix(".yml")] = read
    return found


def _sure(source, times, now):
    """(whether a missing answer is the switch's own, whether the source stands still). After a stop it takes a whole round
    until every switch was read again. Since when it works is only in the cache: without that note the wait begins anew."""
    key = f"netops-state-since-{source}"
    if not states.working(source, times.values(), now):
        cache.delete(key)
        return False, True
    since = cache.get_or_set(key, now, None)
    return now - since >= states.ROUND[source], False


def run(now=None):
    """({state: number of switches}, how many changed, [what was not taken at its word])"""
    if not labels():
        return {}, 0, ["the field is not in NetBox yet: sh setup.sh apply on the server"]
    now = now or timezone.now()
    snmp, backups = _answers(), _backups()
    sure, problems = [], []
    for source, times in (("Netdisco", snmp), ("Oxidized", backups)):
        if times is None:
            continue
        known, still = _sure(source, times, now)
        sure.append(known)
        if still:
            problems.append(f"{source} read no switch lately; none is called silent because of that")
    listed, left_out = listing.build(device_list.rows(), onboard.networks(device_list.SETTINGS))
    listed = {(device["name"], device["address"]) for device in listed}
    chosen = followed().select_related("primary_ip4", "primary_ip6").prefetch_related("tags")
    names = Counter(chosen.values_list("name", flat=True))
    counts, wanted, notes = Counter(), {}, {}
    for device in chosen:
        ip = device.primary_ip4 or device.primary_ip6
        address = str(ip.address.ip) if ip else ""
        about = {
            "snmp": (snmp or {}).get(address),
            # A backup carries only a name.
            "backup": backups.get(device.name) if names[device.name] == 1 else None,
        }
        for what, when in about.items():
            if when and device.created and when < device.created:
                about[what] = None  # of the one that had this name and address before
        managed = sections.MANAGED in {tag.slug for tag in device.tags.all()}
        before = device.custom_field_data.get(states.FIELD)
        read = (about["backup"] if snmp is None else about["snmp"]), about["backup"]
        wanted[device.pk] = states.state(*read, managed, before, now, (sure[0], sure[-1]))
        counts[wanted[device.pk]] += 1
        # The reasons go by name, and one out of use may have the same.
        why = (
            ""
            if (device.name, address) in listed
            else left_out.get(device.name or f"id {device.pk}", "")
        )
        notes[_key(device.pk)] = about | {"why": why, "no_snmp": snmp is None}
    cache.set_many(notes, 3600)
    return dict(counts), _store(wanted), problems


def _store(wanted):
    """Only what changed. Not in the change log: nobody decided it. The row is locked and read again, so that what somebody
    enters in another field at this moment stays."""
    changed = 0
    had = Device.objects.values_list("pk", f"custom_field_data__{states.FIELD}")
    for pk, before in had.iterator():
        if before == wanted.get(pk):
            continue
        with transaction.atomic():
            device = Device.objects.select_for_update().filter(pk=pk)
            if (data := device.values_list("custom_field_data", flat=True).first()) is not None:
                device.update(custom_field_data=data | {states.FIELD: wanted.get(pk)})
                changed += 1
    return changed


NEXT = {
    states.PRE_CONFIG: "It has not answered yet. Paste the lines of Connect a switch into it; this page follows by itself.",
    states.READY: "It is read and backed up. Baseline writes what it has into a branch; after the merge NetBox can push to it.",
    states.MANAGED: "It is read and backed up, and NetBox can push to it.",
    states.SILENT: "It answered before. Is it reachable, and do the login and the SNMP lines still work?",
}


LOGIN = (
    "Does it accept the login for backups, and is its hostname the name it has here? If a line of it looks like a password, it "
    "is not shown here either. On the server, sh automation/foundation.sh logs oxidized says which it is."
)


def next_step(state, about, push=True):
    """`push`: whether the standard for this kind of switch has something that NetBox may push."""
    if not about:
        return "NetBox has not looked at it lately, which it does every 3 minutes: see Operations > Jobs > Switch states."
    if about.get("why"):
        return f"Nothing contacts it: {about['why']}."
    now = timezone.now()
    snmp, backup = (states.fresh(about.get(what), now) for what in ("snmp", "backup"))
    if state in (states.READY, states.MANAGED):
        still = [
            name
            for name, reads in (("Netdisco", snmp or about.get("no_snmp")), ("Oxidized", backup))
            if not reads
        ]
        if still:
            return (
                f"This is the last known state: {' and '.join(still)} did not read it since, nor most others lately. Does "
                "that service run, and do the login and the SNMP lines of the switches still work?"
            )
        if state == states.READY and not push:
            return "It is read and backed up. NetBox does not push to this kind of switch."
    if state not in (states.PARTIAL, states.SILENT):
        return NEXT.get(state, "")
    if snmp and not backup:
        return f"It answers over SNMP, but there is no new configuration of it. {LOGIN}"
    if backup and not snmp and not about.get("no_snmp"):
        if state == states.SILENT:
            return "Its configuration can be read, but it no longer answers over SNMP. Does it still have its SNMP lines?"
        return "Its configuration can be read, but it does not answer over SNMP. Paste the lines of Connect a switch into it."
    return NEXT[states.SILENT]
