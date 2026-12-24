from netbox.api.serializers import NetBoxModelSerializer
from rest_framework import serializers

from ..models import Endpoint


class EndpointSerializer(NetBoxModelSerializer):
    url = serializers.HyperlinkedIdentityField(
        view_name="plugins-api:netops_netbox-api:endpoint-detail"
    )
    mac = serializers.CharField(read_only=True)
    ip = serializers.CharField(read_only=True)

    class Meta:
        model = Endpoint
        fields = (
            "id",
            "url",
            "display",
            "mac",
            "status",
            "kind",
            "switch",
            "port",
            "device",
            "interface",
            "vlan",
            "ip",
            "hostname",
            "category",
            "maker",
            "product",
            "access",
            "asset",
            "first_seen",
            "since",
            "moved",
            "missing_since",
            "created",
            "last_updated",
        )
        brief_fields = ("id", "url", "display", "mac", "status", "switch", "port")
