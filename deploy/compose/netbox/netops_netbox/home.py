"""NetOps > Start: one page with what needs attention, what changed, and a button for every everyday task.

It only reads NetBox and the health page, and shows each person what their permissions allow.
"""

import json
import urllib.request
from datetime import timedelta
from urllib.parse import urlsplit

from dcim.models import Device
from django.core.cache import cache
from django.db.models import Count
from django.db.models.fields.json import KeyTextTransform
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.generic import View
from extras.models import Script
from netbox_config_diff.models import ConfigCompliance
from utilities.views import ConditionalLoginRequiredMixin

from netops_inventory import firmware

from . import device_list
from .models import Endpoint, EndpointKindChoices, EndpointStatusChoices

HEALTH = "http://health:8080/api/v1/endpoints/statuses"
PORTS = {"gitea": 8002, "semaphore": 8003, "health": 8006}
# (script, what the button says, what it is for)
TASKS = (
    (
        "PlanPush",
        "Push to switches",
        "ports and VLANs of a merged branch, or NTP, SNMP and other parts of the standard",
    ),
    (
        "RefreshEndpoints",
        "Read a switch now",
        "who is on which port, without waiting for the next round",
    ),
    (
        "CompareNetwork",
        "Compare with the network",
        "wrong serial numbers, missing ports, cables nobody documented",
    ),
    (
        "StartingConfiguration",
        "Starting configuration",
        "everything a new switch needs, to paste into its console",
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
    except ValueError:
        return {}  # the job firmware_check says what is wrong


def app_url(host, app):
    """Where somebody who opened NetBox as `host` (name or address, with port) opens another page of the platform."""
    here = urlsplit(f"https://{host}")
    if here.hostname.startswith("netbox."):
        port = f":{here.port}" if here.port else ""
        return f"https://{app}.{here.hostname.removeprefix('netbox.')}{port}"
    return f"https://{here.hostname}:{PORTS[app]}"


def problems():
    """[(what, why)] from the health page; asked at most once a minute."""

    def ask():
        try:
            with urllib.request.urlopen(HEALTH, timeout=3) as answer:
                rows = json.load(answer)
        except (OSError, ValueError):
            return [("Health page", "does not answer")]
        found = []
        for row in rows:
            last = (row.get("results") or [{}])[-1]
            if last and not last.get("success", True):
                found.append((row["name"], "; ".join(last.get("errors") or []) or "does not answer"))
        return found

    return cache.get_or_set("netops-problems", ask, 60)


class HomeView(ConditionalLoginRequiredMixin, View):
    def get(self, request):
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
        standard = ConfigCompliance.objects.restrict(user, "view")
        states = dict(standard.values_list("status").annotate(Count("pk")).order_by())
        scripts = {
            script.name: script.pk
            for script in Script.objects.filter(module__file_path="netops.py")
            if user.has_perm("extras.run_script", script)
        }
        devices = Device.objects.restrict(user, "view").filter(platform__isnull=False, status="active")
        shown = (
            devices.annotate(firmware=KeyTextTransform("firmware", "custom_field_data"))
            .exclude(firmware=None)
            .values("platform__name", "platform__slug", "device_type__model", "firmware")
            .annotate(count=Count("pk"))
            .order_by("platform__name", "device_type__model", "-count")[:15]
        )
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
                "differs": standard.filter(status="diff").select_related("device")[:8],
                "states": states,
                "in_standard": states.get("compliant", 0),
                "compared": sum(states.values()),
                "tasks": [
                    (f"/extras/scripts/{scripts[name]}/", label, text)
                    for name, label, text in TASKS
                    if name in scripts
                ],
                "may_branch": user.has_perm("netbox_branching.add_branch"),
                "firmware": shown,
                "unread": devices.filter(serial="").count(),
                "apps": {app: app_url(request.get_host(), app) for app in PORTS},
            },
        )
