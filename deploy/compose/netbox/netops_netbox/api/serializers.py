from netbox.api.serializers import NetBoxModelSerializer
from rest_framework import serializers

from ..models import Endpoint


class EndpointSerializer(NetBoxModelSerializer):
    url = serializers.HyperlinkedIdentityField(
        view_name="plugins-api:netops_netbox-api:endpoint-detail"
    )
    mac = serializers.CharField(read_only=True)
    ip = serializers.CharField(read_only=True)
    # `status` is what was stored last; false here means the source has not confirmed it lately.
    confirmed = serializers.BooleanField(read_only=True)
    nac_state = serializers.CharField(read_only=True)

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
            "confirmed",
            "source",
            "observed",
            "collected",
            "basis",
            "retained",
            "nac_source",
            "nac_state",
            "nac_reported",
            "nac_collected",
            "nac_retained",
            "created",
            "last_updated",
        )
        brief_fields = ("id", "url", "display", "mac", "status", "switch", "port")


class _Lines(serializers.ListField):
    # A trunk with every second VLAN is a line of 10,000 characters.
    child = serializers.CharField(max_length=25000, trim_whitespace=False)


class DifferenceSerializer(serializers.Serializer):
    """One of `sections.compare`."""

    on = serializers.CharField(max_length=1000)
    state = serializers.ChoiceField(choices=("netbox", "switch", "both"))
    switch = _Lines(max_length=1000)
    netbox = _Lines(max_length=1000)


class CountingSerializer(serializers.Serializer):
    """What the push job tells before it changes a switch."""

    counting = serializers.IntegerField(min_value=1, max_value=600)  # minutes


class AgreedSerializer(serializers.Serializer):
    """What the push job tells after it changed a switch."""

    was = serializers.RegexField(r"^[0-9a-f]{64}$")  # SHA256 of the text it started from
    agreed = serializers.CharField(max_length=2_000_000, trim_whitespace=False)
    differences = DifferenceSerializer(many=True, max_length=10_000)
