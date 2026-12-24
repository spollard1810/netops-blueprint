from netbox.api.viewsets import NetBoxReadOnlyModelViewSet

from ..filtersets import EndpointFilterSet
from ..models import Endpoint
from .serializers import EndpointSerializer


class EndpointViewSet(NetBoxReadOnlyModelViewSet):
    queryset = Endpoint.objects.all()
    serializer_class = EndpointSerializer
    filterset_class = EndpointFilterSet
