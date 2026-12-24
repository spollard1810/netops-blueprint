"""Read-only pages from NetBox's generic views: the endpoint list, one endpoint, and the same table as a tab on a
switch and on a port."""

from dcim.models import Device, Interface
from django import forms
from netbox.forms import NetBoxModelFilterSetForm
from netbox.object_actions import BulkExport
from netbox.ui import attrs, layout, panels
from netbox.views import generic
from utilities.forms.fields import DynamicModelMultipleChoiceField
from utilities.forms.rendering import FieldSet
from utilities.forms.widgets import DateTimePicker
from utilities.views import ViewTab, register_model_view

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


class IdentityPanel(panels.ObjectAttributesPanel):
    title = "Endpoint"
    mac = attrs.TextAttr("mac", label="MAC address", style="font-monospace", copy_button=True)
    kind = attrs.ChoiceAttr("kind")
    asset = attrs.RelatedObjectAttr("asset", linkify=True, label="Camera")
    category = attrs.TextAttr("category", label="Type")
    maker = attrs.TextAttr("maker")
    product = attrs.TextAttr("product")
    access = attrs.TextAttr("access", label="NAC status")
    ip = attrs.TextAttr("ip", label="IP address")
    hostname = attrs.TextAttr("hostname")
    first_seen = attrs.DateTimeAttr("first_seen", label="First seen")


@register_model_view(Endpoint, "list", path="", detail=False)
class EndpointListView(generic.ObjectListView):
    queryset = Endpoint.objects.select_related("device__site", "interface", "asset")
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
        return parent.netops_endpoints.restrict(request.user, "view").select_related(
            "device__site", "interface", "asset"
        )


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
