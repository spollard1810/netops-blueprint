"""Buttons on the device page: Read now on every device with a management address; on a switch with a pushed standard
Baseline, and once one is merged Branch preview and Plan push, and Changed by hand when somebody did. Plan push also on the page
of a merged branch. On the page of a switch's port: Show port and Port action. All but Changed by hand open their script
(deploy/compose/netbox/scripts/netops.py) with the device or port filled in, and are shown only to users who may run it
(gitops/netbox/access.yml)."""

from django.urls import reverse
from django.utils.html import format_html, format_html_join
from netbox.plugins import PluginTemplateExtension

from netops_inventory.states import FIELD, PARTIAL, PRE_CONFIG

from . import follow, proposals, sections, states

REFRESH = (("RefreshEndpoints", "Read now", "secondary"),)
CONNECT = (("ConnectSwitch", "Connect a switch", "primary"),)
BASELINE = (("Baseline", "Baseline", "primary"),)
BUTTONS = (
    ("BranchPreview", "Branch preview", "info"),
    ("PlanPush", "Plan push", "primary"),
)


PORT = (("ShowPort", "Show port", "secondary"), ("PortAction", "Port action", "primary"))


def _links(user, buttons, query):
    from extras.models import Script

    scripts = {s.name: s for s in Script.objects.filter(module__file_path="netops.py")}
    allowed = [
        (color, f"/extras/scripts/{scripts[name].pk}/?{query}", label)
        for name, label, color in buttons
        if name in scripts and user.has_perm("extras.run_script", scripts[name])
    ]
    return format_html_join(" ", '<a class="btn btn-sm btn-{}" href="{}">{}</a>', allowed)


def _by_hand(user, device):
    row = follow.changed([device]).first() if user.has_perm("core.view_datafile") else None
    if row is None:
        return ""
    return format_html(
        '<a class="btn btn-sm btn-warning" href="{}?device={}">Changed by hand ({})</a> ',
        reverse("plugins:netops_netbox:changed_on_switches"),
        device.pk,
        len(proposals.by_head(row.differences)),
    )


class DeviceButtons(PluginTemplateExtension):
    models = ["dcim.device"]

    def buttons(self):
        device, user = self.context["object"], self.context["request"].user
        buttons = REFRESH if device.primary_ip else ()
        if (device.get_config_context().get("standard") or {}).get("push"):
            managed = device.tags.filter(slug=sections.MANAGED).exists()
            buttons += BUTTONS if managed else BASELINE
        links = _links(user, buttons, f"device={device.pk}") if buttons else ""
        return format_html("{}{}", _by_hand(user, device), links)

    def right_page(self):
        """How far a switch is, by what it answered, and what to do next."""
        from netbox_branching.utilities import deactivate_branch

        with deactivate_branch():  # a branch keeps the state of the day it was made
            return self._state(self.context["object"].pk, self.context["request"].user)

    def _state(self, pk, user):
        device = states.followed().filter(pk=pk).first()
        if device is None:
            return ""
        standard = device.get_config_context().get("standard") or {}
        state, about = device.custom_field_data.get(FIELD), states.evidence(device.pk)
        kind = device.platform.slug
        connect = ""
        if state in (None, PRE_CONFIG, PARTIAL) and kind in sections.CONNECT:
            connect = _links(user, CONNECT, f"kind={kind}")
        return self.render(
            "netops_netbox/state.html",
            extra_context={
                "state": state,
                "label": states.labels().get(state) or "Not looked at yet",
                "about": about,
                "managed": device.tags.filter(slug=sections.MANAGED).exists(),
                "next": states.next_step(state, about, bool(standard.get("push"))),
                "connect": connect,
            },
        )


class BranchButtons(PluginTemplateExtension):
    models = ["netbox_branching.branch"]

    def buttons(self):
        branch, user = self.context["object"], self.context["request"].user
        return _links(user, BUTTONS[1:], f"branch={branch.pk}") if branch.status == "merged" else ""


class PortButtons(PluginTemplateExtension):
    models = ["dcim.interface"]

    def buttons(self):
        port, user = self.context["object"], self.context["request"].user
        platform = port.device.platform.slug if port.device.platform else ""
        if platform not in ("eos", "ios") or port.is_virtual or port.mgmt_only:
            return ""
        return _links(user, PORT, f"device={port.device_id}&port={port.pk}")


template_extensions = [DeviceButtons, BranchButtons, PortButtons]
