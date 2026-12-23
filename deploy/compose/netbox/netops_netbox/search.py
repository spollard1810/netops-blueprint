from netbox.search import SearchIndex

from .models import Endpoint


class EndpointIndex(SearchIndex):
    model = Endpoint
    fields = (("formats", 50), ("hostname", 300), ("ip", 300))
    display_attrs = ("status", "device", "port", "vlan", "asset")


indexes = [EndpointIndex]
