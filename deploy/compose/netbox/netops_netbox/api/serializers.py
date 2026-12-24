from netbox.api.serializers import NetBoxModelSerializer
from rest_framework import serializers

from ..models import Endpoint


class IdentitySerializer(serializers.Serializer):
    """What another system knows about one MAC address (netops_inventory.endpoints.IDENTITY)."""

    mac = serializers.CharField(max_length=32)
    category = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True)
    maker = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True)
    product = serializers.CharField(max_length=128, required=False, allow_blank=True, allow_null=True)
    hostname = serializers.CharField(max_length=255, required=False, allow_blank=True, allow_null=True)
    access = serializers.CharField(max_length=32, required=False, allow_blank=True, allow_null=True)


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
