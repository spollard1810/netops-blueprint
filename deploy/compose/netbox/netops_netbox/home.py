"""NetOps > Start: one page with what needs attention, what changed, and a button for every everyday task.

It only reads NetBox and the health page, and shows each person what their permissions allow.
"""

import json
import urllib.request
from collections import Counter
from datetime import UTC, timedelta
from urllib.parse import urlsplit

import yaml
from dcim.models import Device
from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Q
from django.db.models.fields.json import KeyTextTransform
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.generic import View
from extras.models import Script
from netbox_config_diff.models import ConfigCompliance
from utilities.views import ConditionalLoginRequiredMixin

from netops_inventory import firmware, reviews
from netops_inventory.states import FIELD, STATES

from . import device_list, follow, proposals, states
from .models import Endpoint, EndpointKindChoices, EndpointStatusChoices

CONFIG = settings.PLUGINS_CONFIG["netops_netbox"]
# (script, what the button says, what it is for)
TASKS = (
    (
        "PlanPush",
        "Push to switches",
        "ports and VLANs of a merged branch, or NTP, SNMP and other parts of the standard",
    ),
    (
        "Baseline",
        "Baseline",
        "write what a switch has today into a branch; after the merge NetBox can push to it",
    ),
    (
        "RefreshEndpoints",
        "Read a switch now",
        "who is on which port, and what somebody changed on it by hand, without waiting for the next round",
    ),
    (
        "Check",
        "Check now",
        "what an import would do, and why a device is missing; the tunnels of an SD-WAN router",
    ),
    (
        "CompareNetwork",
        "Compare with the network",
        "wrong serial numbers, missing ports, cables nobody documented",
    ),
    (
        "ConnectSwitch",
        "Connect a switch",
        "the SNMP and syslog lines that let the platform read a switch in use, to paste into it",
    ),
    (
        "StartingConfiguration",
        "Starting configuration",
        "everything a new switch needs, to paste into its console",
    ),
    (
        "SuggestDescriptions",
        "Suggest port descriptions",
        "a branch with a description for every port without one that leads to a camera, an access point or a switch",
    ),
    ("NewTemplate", "New template", "make lines of one switch the rule for all of them"),
    (
        "CheckTemplates",
        "Check templates",
        "how every switch meets the standard, also for a change not merged yet",
    ),
)


def _firmware():
    try:
        return firmware.rules(device_list.SETTINGS.parent / "firmware.yml")
    except (ValueError, yaml.YAMLError):
        return {}  # the checks of a pull request and the job firmware_check say what is wrong


def app_url(host, app):
    """Where somebody who opened NetBox as `host` (name or address, with port) opens another page of the platform."""
    here = urlsplit(f"https://{host}")
    if here.hostname.startswith("netbox."):
        port = f":{here.port}" if here.port else ""
        return f"https://{app}.{here.hostname.removeprefix('netbox.')}{port}"
    return f"https://{here.hostname}:{CONFIG['web_ports'][app]}"


def _reports(rows):
    # Gatus may be up while upkeep has never delivered any results (e.g. after a restart).
    required = {"Backup", "Jobs", "Polling", "Configurations", "Services"}
    found = []
    for row in rows:
        if row["name"] == "Test":
            continue
        results = row.get("results")
        if not results or "success" not in results[-1]:
            continue
        required.discard(row["name"])
        if not results[-1]["success"]:
            found.append((row["name"], "Check the health page for details"))
    if required:
        found.append(("Awaiting reports", ", ".join(sorted(required))))
    return found


def _exceptions(devices, today):
    try:
        rows = reviews.exceptions(device_list.SETTINGS.parent / "compliance-exceptions.yml")
    except (OSError, ValueError, yaml.YAMLError):
        return [], "Cannot read compliance exceptions. Check the reviewed settings."
    if not rows:
        return [], ""
    visible = {
        (device.name, device.serial): device
        for device in devices.filter(name__in={row["device"] for row in rows}).only("name", "serial")
    }
    notes = []
    for row in rows:
        if device := visible.get((row["device"], row["serial"])):
            notes.append((device, row, row["expires"] < today))
    return notes, ""


def problems():
    """[(what, why)] from the health page; asked at most once a minute."""

    def ask():
        try:
            with urllib.request.urlopen(
                f"{CONFIG['health_internal']}/api/v1/endpoints/statuses", timeout=3
            ) as answer:
                rows = json.load(answer)
        except (OSError, ValueError):
            return [("Health page", "does not answer")]
        return _reports(rows)

    return cache.get_or_set("netops-problems", ask, 60)


class HomeView(ConditionalLoginRequiredMixin, View):
    def get(self, request):
        from netbox_branching.utilities import deactivate_branch

        user, day = request.user, timezone.now() - timedelta(days=1)
        endpoints = Endpoint.objects.restrict(user, "view")
        listed = reverse("plugins:netops_netbox:endpoint_list")
        since = day.strftime("%Y-%m-%dT%H:%M:%S")
        missing = EndpointStatusChoices.MISSING
        cameras = endpoints.filter(kind=EndpointKindChoices.CAMERA)
        changes = (
            (
                "Moved in 24 hours",
                endpoints.filter(moved__gte=day).count(),
                f"{listed}?moved_after={since}",
            ),
            (
                "New in 24 hours",
                endpoints.filter(first_seen__gte=day).count(),
                f"{listed}?new_after={since}",
            ),
            ("Missing", endpoints.filter(status=missing).count(), f"{listed}?status={missing}"),
            (
                "Missing cameras",
                cameras.filter(status=missing).count(),
                f"{listed}?status={missing}&kind={EndpointKindChoices.CAMERA}",
            ),
        )
        devices = Device.objects.restrict(user, "view").filter(status="active")
        switches = states.switches(devices)
        with deactivate_branch():  # a branch keeps the states of the day it was made
            reached = Counter(
                states.followed(devices).values_list(f"custom_field_data__{FIELD}", flat=True)
            )
        labels = states.labels()
        coverage = switches.aggregate(
            total=Count("pk"),
            no_ip=Count("pk", filter=Q(primary_ip4=None, primary_ip6=None)),
            no_serial=Count("pk", filter=Q(serial="")),
        )
        standard = ConfigCompliance.objects.restrict(user, "view").filter(device__in=switches)
        notes, problem = _exceptions(switches, timezone.now().astimezone(UTC).date())
        compared = dict(standard.values_list("status").annotate(Count("pk")).order_by())
        scripts = {
            script.name: script.pk
            for script in Script.objects.filter(module__file_path="netops.py")
            if user.has_perm("extras.run_script", script)
        }
        devices = devices.filter(platform__isnull=False)
        shown = (
            devices.annotate(firmware=KeyTextTransform("firmware", "custom_field_data"))
            .exclude(firmware=None)
            .values("platform__name", "platform__slug", "device_type__model", "firmware")
            .annotate(count=Count("pk"))
            .order_by("platform__name", "device_type__model", "-count")[:15]
        )
        by_hand = []
        if user.has_perm("core.view_datafile"):
            # The newest first: what NetBox cannot take over stays in the list, and must not hide it.
            rows = sorted(
                follow.changed(Device.objects.restrict(user, "view")),
                key=lambda row: max(
                    (
                        note.get("since", "")
                        for note in row.differences
                        if note["state"] in proposals.BY_HAND
                    ),
                    default="",
                ),
                reverse=True,
            )
            by_hand = [(row.device, len(proposals.by_head(row.differences))) for row in rows]
        rules = _firmware()
        for row in shown:
            rule = firmware.wanted(rules, row["device_type__model"])
            row["wanted"] = (
                rule and not firmware.same(rule["version"], row["firmware"]) and rule["version"]
            )
        return render(
            request,
            "netops_netbox/home.html",
            {
                "changes": changes,
                "problems": problems(),
                "by_hand": by_hand,
                "differs": standard.filter(status="diff").select_related("device")[:8],
                "states": compared,
                "in_standard": compared.get("compliant", 0),
                "compared": sum(compared.values()),
                "tasks": [
                    (f"/extras/scripts/{scripts[name]}/", label, text)
                    for name, label, text in TASKS
                    if name in scripts
                ],
                "may_branch": user.has_perm("netbox_branching.add_branch"),
                "firmware": shown,
                "coverage": coverage,
                "reached": [(name, labels[name], reached[name]) for name in STATES if name in labels],
                "connect": scripts.get("ConnectSwitch"),
                "exceptions": notes,
                "exception_problem": problem,
                "apps": {app: app_url(request.get_host(), app) for app in CONFIG["web_ports"]},
            },
        )
