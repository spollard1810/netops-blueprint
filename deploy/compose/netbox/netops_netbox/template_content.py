"""Buttons on the device page: Refresh endpoints on every device with a management address, and Branch preview and Plan
push on a switch with a pushed standard and a merged baseline. Plan push also on the page of a merged branch. On the page of a switch's port: Show port and Port
action. Each opens its script (deploy/compose/netbox/scripts/netops.py) with the device or port filled in, and is shown only
to users who may run it (gitops/netbox/access.yml)."""

from django.utils.html import format_html, format_html_join
from netbox.plugins import PluginTemplateExtension

from . import sections

REFRESH = (("RefreshEndpoints", "Refresh endpoints", "secondary"),)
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
    return format_html_join(
        " ", '<a class="btn btn-sm btn-{}" href="{}">{}</a>', allowed
    ) or format_html("")


class DeviceButtons(PluginTemplateExtension):
    models = ["dcim.device"]

    def buttons(self):
        device, user = self.context["object"], self.context["request"].user
        standard = device.get_config_context().get("standard") or {}
        buttons = (REFRESH if device.primary_ip else ()) + (
            BUTTONS
            if standard.get("push") and device.tags.filter(slug=sections.MANAGED).exists()
            else ()
        )
        return _links(user, buttons, f"device={device.pk}") if buttons else ""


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
