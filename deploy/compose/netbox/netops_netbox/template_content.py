"""Buttons on the device page of a switch with a pushed standard: Branch preview, Plan push, Push. Each opens its
script (deploy/compose/netbox/scripts/netops.py) with the device filled in, and is shown only to users who may run it
(gitops/netbox/access.yml)."""

from django.utils.html import format_html, format_html_join
from netbox.plugins import PluginTemplateExtension

BUTTONS = (
    ("BranchPreview", "Branch preview", "info"),
    ("PlanPush", "Plan push", "primary"),
    ("Push", "Push", "danger"),
)


class DeviceButtons(PluginTemplateExtension):
    models = ["dcim.device"]

    def buttons(self):
        from extras.models import Script

        device, user = self.context["object"], self.context["request"].user
        standard = device.get_config_context().get("standard") or {}
        if not standard.get("push"):
            return ""
        scripts = {s.name: s for s in Script.objects.filter(module__file_path="netops.py")}
        allowed = [
            (f"/extras/scripts/{scripts[name].pk}/?device={device.pk}", color, label)
            for name, label, color in BUTTONS
            if name in scripts and user.has_perm("extras.run_script", scripts[name])
        ]
        return format_html_join(
            " ",
            '<a class="btn btn-sm btn-{}" href="{}">{}</a>',
            ((c, u, label) for u, c, label in allowed),
        ) or format_html("")


template_extensions = [DeviceButtons]
