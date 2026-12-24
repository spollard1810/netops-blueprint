from netbox.api.authentication import TokenWritePermission
from netbox.api.viewsets import NetBoxReadOnlyModelViewSet
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from .. import sync
from ..filtersets import EndpointFilterSet
from ..models import Endpoint
from .serializers import EndpointSerializer, IdentitySerializer

MOST = 1000  # records of one call


class EndpointViewSet(NetBoxReadOnlyModelViewSet):
    queryset = Endpoint.objects.all()
    serializer_class = EndpointSerializer
    filterset_class = EndpointFilterSet

    @action(detail=False, methods=["post"], permission_classes=[TokenWritePermission])
    def identify(self, request):
        """Say what devices are, by MAC address (job `identify`). Never creates an endpoint."""
        if not request.user.has_perm("netops_netbox.change_endpoint"):
            raise PermissionDenied()
        if not isinstance(request.data, list) or len(request.data) > MOST:
            raise ValidationError(f"a list of at most {MOST} records")
        records = IdentitySerializer(data=request.data, many=True)
        records.is_valid(raise_exception=True)
        allowed = Endpoint.objects.restrict(request.user, "change")
        return Response(sync.identify(records.validated_data, allowed))
