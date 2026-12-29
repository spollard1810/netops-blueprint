"""The pages of the plugin. From NetBox's generic views, to read: the endpoint list, one endpoint, and the same table as a tab
on a switch and on a port. What a push would change, marked in the switch's own configuration: a tab on the switch, and one
page for all switches of the active branch. And what somebody changed on switches by hand, to accept it."""

from datetime import datetime

from dcim.choices import DeviceStatusChoices
from dcim.models import Device, Interface
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.core.paginator import Paginator
from django.shortcuts import redirect, render
from django.utils.html import format_html
from django.views.generic import View
from netbox.forms import NetBoxModelFilterSetForm
from netbox.object_actions import BulkExport
from netbox.ui import attrs, layout, panels
from netbox.views import generic
from utilities.forms.fields import DynamicModelMultipleChoiceField
from utilities.forms.rendering import FieldSet
from utilities.forms.widgets import DateTimePicker
from utilities.views import ConditionalLoginRequiredMixin, ViewTab, register_model_view

from . import follow, preview, proposals, sections
from .filtersets import EndpointFilterSet
from .models import Endpoint, EndpointKindChoices, EndpointStatusChoices
from .tables import EndpointTable


class EndpointFilterForm(NetBoxModelFilterSetForm):
    model = Endpoint
    fieldsets = (
        FieldSet("q", "mac", "status", "kind", "category"),
        FieldSet("device_id", "vlan", name="Location"),
        FieldSet("new_after", "moved_after", name="Changes"),
    )
    mac = forms.CharField(required=False, label="MAC address")
    status = forms.MultipleChoiceField(choices=EndpointStatusChoices, required=False)
    kind = forms.MultipleChoiceField(choices=EndpointKindChoices, required=False)
    category = forms.CharField(required=False, label="Type")
    device_id = DynamicModelMultipleChoiceField(
        queryset=Device.objects.all(), required=False, label="Switch"
    )
    vlan = forms.IntegerField(required=False, label="VLAN")
    new_after = forms.DateTimeField(required=False, label="First seen after", widget=DateTimePicker())
    moved_after = forms.DateTimeField(required=False, label="Moved after", widget=DateTimePicker())


class LocationPanel(panels.ObjectAttributesPanel):
    title = "Location"
    status = attrs.ChoiceAttr("status")
    device = attrs.RelatedObjectAttr("device", linkify=True, label="Switch")
    switch = attrs.TextAttr("switch", label="Switch (reported)")
    interface = attrs.RelatedObjectAttr("interface", linkify=True, label="Port")
    port = attrs.TextAttr("port", label="Port (reported)")
    vlan = attrs.TextAttr("vlan", label="VLAN")
    since = attrs.DateTimeAttr("since", label="On this port since")
    moved = attrs.DateTimeAttr("moved", label="Last moved")
    missing_since = attrs.DateTimeAttr("missing_since", label="Missing since")
    source = attrs.TextAttr("source", label="Source")
    observed = attrs.DateTimeAttr("observed", label="Observed by the source")
    collected = attrs.DateTimeAttr("collected", label="Collected by NetBox")
    basis = attrs.TextAttr("basis", label="Confidence basis")


class IdentityPanel(panels.ObjectAttributesPanel):
    title = "Endpoint"
    mac = attrs.TextAttr("mac", label="MAC address", style="font-monospace", copy_button=True)
    kind = attrs.ChoiceAttr("kind")
    asset = attrs.RelatedObjectAttr("asset", linkify=True, label="Camera")
    category = attrs.TextAttr("shown_category", label="Type")
    maker = attrs.TextAttr("shown_maker", label="Maker")
    product = attrs.TextAttr("shown_product", label="Product")
    access = attrs.TextAttr("shown_access", label="NAC status")
    nac_source = attrs.TextAttr("nac_source", label="Type source")
    nac_state = attrs.TextAttr("nac_state", label="Type evidence")
    nac_reported = attrs.TextAttr("nac_reported", label="Type source's time (no zone)")
    nac_collected = attrs.DateTimeAttr("nac_collected", label="Type received")
    ip = attrs.TextAttr("shown_ip", label="IP address")
    hostname = attrs.TextAttr("shown_hostname", label="Hostname")
    first_seen = attrs.DateTimeAttr("first_seen", label="First seen")


@register_model_view(Endpoint, "list", path="", detail=False)
class EndpointListView(generic.ObjectListView):
    # The table reads the switch, port and site of its rows, a page or a part of an export at a time (plugins.py).
    queryset = Endpoint.objects.all()
    filterset = EndpointFilterSet
    filterset_form = EndpointFilterForm
    table = EndpointTable
    actions = (BulkExport,)


@register_model_view(Endpoint)
class EndpointView(generic.ObjectView):
    queryset = Endpoint.objects.all()
    template_name = "generic/object.html"
    actions = ()
    layout = layout.SimpleLayout(left_panels=[LocationPanel()], right_panels=[IdentityPanel()])


class _EndpointsTab(generic.ObjectChildrenView):
    child_model = Endpoint
    table = EndpointTable
    filterset = EndpointFilterSet
    actions = (BulkExport,)
    template_name = "generic/object_children.html"

    def get_children(self, request, parent):
        return parent.netops_endpoints.restrict(request.user, "view")


def _tab():
    return ViewTab(
        label="Endpoints",
        badge=lambda parent: parent.netops_endpoints.count(),
        permission="netops_netbox.view_endpoint",
        hide_if_empty=True,
    )


@register_model_view(Device, "netops_endpoints", path="endpoints")
class DeviceEndpointsView(_EndpointsTab):
    queryset = Device.objects.all()
    tab = _tab()


@register_model_view(Interface, "netops_endpoints", path="endpoints")
class InterfaceEndpointsView(_EndpointsTab):
    queryset = Interface.objects.all()
    tab = _tab()


def _planned(device):
    found = preview.preview(device, settings.PLUGINS_CONFIG["netops_netbox"]["observed_source"])
    rows = found.get("rows") or []
    return found | {
        "added": sum(mark == "+" for mark, _ in rows),
        "removed": sum(mark == "-" for mark, _ in rows),
    }


def _branch():
    from netbox_branching.contextvars import active_branch

    return active_branch.get()


@register_model_view(Device, "netops_planned", path="planned-config")
class PlannedConfigView(generic.ObjectView):
    """The switch's last fetched configuration with the lines a push would remove and add."""

    queryset = Device.objects.all()
    template_name = "netops_netbox/planned.html"
    additional_permissions = ["core.view_datafile"]
    tab = ViewTab(
        label="Planned config",
        permission="core.view_datafile",
        visible=lambda device: bool(device.platform and device.platform.slug in sections.HIER_OS),
        weight=2100,
    )

    def get_extra_context(self, request, instance):
        found = _planned(instance)
        only = "changes" in request.GET
        if only and "rows" in found:
            found["rows"] = sections.changed_blocks(found["rows"])
        rows = found.get("rows") or []
        return {
            "found": found,
            "first": next((n for n, (mark, _) in enumerate(rows) if mark != " "), None),
            "only": only,
            "branch": _branch(),
            "managed": instance.tags.filter(slug=sections.MANAGED).exists(),
        }


class BranchChangesView(ConditionalLoginRequiredMixin, PermissionRequiredMixin, View):
    """Every switch the active branch changes, with only the blocks that change."""

    permission_required = ("dcim.view_device", "core.view_datafile")

    def get(self, request):
        branch = _branch()
        ids = [device.pk for device in preview.devices_changed(branch)] if branch else []
        devices = Device.objects.restrict(request.user, "view").filter(
            pk__in=ids, platform__slug__in=sections.HIER_OS
        )
        page = Paginator(devices.order_by("name"), 25).get_page(request.GET.get("page"))
        found = [_planned(device) for device in page]
        for item in found:
            item["rows"] = sections.changed_blocks(item.get("rows") or [])
        return render(
            request,
            "netops_netbox/branch_changes.html",
            {"branch": branch, "page": page, "found": found},
        )


class ChangedOnSwitchesView(ConditionalLoginRequiredMixin, PermissionRequiredMixin, View):
    """What somebody changed on switches by hand and NetBox does not say yet. It stays on the switches: a push never takes it back.
    Accepting it makes a branch with the switches' values; nothing is sent from here."""

    permission_required = ("dcim.view_device", "core.view_datafile")
    to_decide = ("netbox_branching.add_branch", "dcim.change_interface", "ipam.change_vlan")

    def get(self, request):
        from netbox_branching.choices import BranchStatusChoices
        from netbox_branching.models import Branch

        devices, only = Device.objects.restrict(request.user, "view"), request.GET.get("device", "")
        if only.isdecimal():
            devices = devices.filter(pk=only)
        page = Paginator(follow.changed(devices), 25).get_page(request.GET.get("page"))
        branches = Branch.objects.restrict(request.user, "view")
        already = proposals.waiting([row.device for row in page], branches)
        open_branches = branches.filter(
            tags__slug=sections.FOUND, status__in=BranchStatusChoices.WORKING
        )
        return render(
            request,
            "netops_netbox/changed.html",
            {
                "page": page,
                "found": [(row.device, _changes(row, already)) for row in page],
                "unread": follow.unread(devices),
                "branches": open_branches.select_related("owner"),
                "may_decide": request.user.has_perms(self.to_decide),
                "only": only if only.isdecimal() else "",
                "without": devices.filter(
                    platform__slug__in=sections.HIER_OS, status=DeviceStatusChoices.STATUS_ACTIVE
                )
                .exclude(tags__slug=sections.MANAGED)
                .count(),
            },
        )

    def post(self, request):
        if not request.user.has_perms(self.to_decide):
            return self.handle_no_permission()
        wanted = {}
        for value in request.POST.getlist("pk"):
            device, saw, head = (value.split(" ", 2) + ["", ""])[:3]
            if device.isdecimal() and head:
                wanted.setdefault(int(device), {})[head] = saw
        if wanted:
            choice = proposals.NETBOX if "netbox" in request.POST else proposals.SWITCH
            job = proposals.AcceptChanges.enqueue(user=request.user, wanted=wanted, choice=choice)
            said = '<a href="{}">Started</a>. NetBox tells you at the bell when it is done.'
            messages.success(request, format_html(said, job.get_absolute_url()))
        else:
            messages.warning(request, "Tick at least one line first.")
        return redirect(request.get_full_path())


def _changes(row, already):
    """For the page: one entry per port or VLAN that somebody changed on this switch."""
    found = []
    for head, notes in proposals.by_head(row.differences).items():
        since = max((note["since"] for note in notes), default="")
        gone = head.startswith("interface ") and notes[0]["netbox"] == [head]
        found.append(
            {
                "value": f"{row.device_id} {proposals.shown(notes)} {head}",
                "name": head.removeprefix("interface ").replace("vlan ", "VLAN "),
                "switch": [line for note in notes for line in note["switch"]],
                "netbox": [line for note in notes for line in note["netbox"]],
                "since": datetime.fromisoformat(since) if since else None,
                "by": sorted({name for note in notes for name in note["by"]}),
                "both": any(note["state"] == "both" for note in notes),
                "gone": gone,
                "branch": already.get((row.device_id, head)),
            }
        )
    return found
