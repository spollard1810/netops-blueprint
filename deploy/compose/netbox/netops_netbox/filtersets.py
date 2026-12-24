import django_filters
from dcim.models import Device, Interface, Site
from django.db.models import Q
from netbox.filtersets import NetBoxModelFilterSet
from utilities.filtersets import register_filterset

from netops_inventory import endpoints

from .models import Endpoint, EndpointKindChoices, EndpointStatusChoices


@register_filterset
class EndpointFilterSet(NetBoxModelFilterSet):
    status = django_filters.MultipleChoiceFilter(choices=EndpointStatusChoices)
    kind = django_filters.MultipleChoiceFilter(choices=EndpointKindChoices)
    mac = django_filters.CharFilter(method="by_mac", label="MAC address (any notation)")
    site_id = django_filters.ModelMultipleChoiceFilter(
        field_name="device__site", queryset=Site.objects.all(), label="Site (ID)"
    )
    device_id = django_filters.ModelMultipleChoiceFilter(
        queryset=Device.objects.all(), label="Switch (ID)"
    )
    interface_id = django_filters.ModelMultipleChoiceFilter(
        queryset=Interface.objects.all(), label="Port (ID)"
    )
    new_after = django_filters.IsoDateTimeFilter(
        field_name="first_seen", lookup_expr="gte", label="First seen after"
    )
    moved_after = django_filters.IsoDateTimeFilter(
        field_name="moved", lookup_expr="gte", label="Moved after"
    )

    class Meta:
        model = Endpoint
        fields = ("id", "switch", "port", "vlan", "hostname", "category", "maker", "product", "access")

    def by_mac(self, queryset, name, value):
        mac = endpoints.normalize(value)
        return queryset.filter(mac=mac) if mac else queryset.none()

    def search(self, queryset, name, value):
        value = value.strip()
        if not value:
            return queryset
        return queryset.filter(
            Q(formats__icontains=value)
            | Q(hostname__icontains=value)
            | Q(switch__icontains=value)
            | Q(category__icontains=value)
            | Q(product__icontains=value)
            | Q(asset__name__icontains=value)
            | Q(ip__startswith=value)
        )
