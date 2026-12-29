from datetime import timedelta
from hashlib import sha256

from dcim.models import Device
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from netbox.api.viewsets import NetBoxReadOnlyModelViewSet
from netbox_branching.choices import BranchStatusChoices
from netbox_branching.models import Branch
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from .. import follow, preview
from ..filtersets import EndpointFilterSet
from ..models import Endpoint, SwitchPorts
from .serializers import AgreedSerializer, CountingSerializer, EndpointSerializer


class EndpointViewSet(NetBoxReadOnlyModelViewSet):
    queryset = Endpoint.objects.all()
    serializer_class = EndpointSerializer
    filterset_class = EndpointFilterSet


class AgreedView(GenericAPIView):
    """What a switch and NetBox had when they were last the same, for the push job (netops.intent).

    GET    `agreed`, "" while nobody compared them; `scope`, with ?branch=ID the ports and VLANs that merged branch changed
           something about, also where that only follows from it;
           `approved`, which merge each port and VLAN has its values from
    PATCH  {counting: minutes}: the job is about to change the switch, which puts its old configuration back within that time unless
           the job confirms. What a backup shows until then settles nothing.
           Else: the job changed the switch and tells what both have now. Refused (409) when NetBox learned something else since
           the job read it: it reads again."""

    queryset = SwitchPorts.objects.all()  # the permissions are those on this model
    serializer_class = AgreedSerializer

    def get(self, request, pk):
        device = get_object_or_404(Device.objects.restrict(request.user, "view"), pk=pk)
        rows = SwitchPorts.objects.restrict(request.user, "view").filter(device=device)
        if rows.exclude(under_way={}).exists():
            follow.finish(device)
        row, scope = rows.first(), None
        if number := request.query_params.get("branch"):
            merged = Branch.objects.filter(status=BranchStatusChoices.MERGED)
            branch = merged.filter(pk=number).first() if number.isdecimal() else None
            if branch is None:
                return Response(
                    {"branch": f"There is no merged branch {number[:20]}."}, status.HTTP_400_BAD_REQUEST
                )
            scope = sorted(preview.heads(branch, device))
        return Response(
            {
                "agreed": row.agreed if row else "",
                "scope": scope,
                "approved": preview.approved(device),
            }
        )

    def patch(self, request, pk):
        if "counting" in request.data:
            told = CountingSerializer(data=request.data)
            told.is_valid(raise_exception=True)
            until = timezone.now() + timedelta(minutes=told.validated_data["counting"])
            rows = SwitchPorts.objects.restrict(request.user, "change")
            get_object_or_404(rows, device=pk)
            rows.filter(device=pk).update(counting=until)
            return Response({"counting": until})
        told = self.get_serializer(data=request.data)
        told.is_valid(raise_exception=True)
        told = told.validated_data
        with transaction.atomic():
            rows = SwitchPorts.objects.restrict(request.user, "change").select_for_update()
            row = get_object_or_404(rows, device=pk)
            if not row.agreed or sha256(row.agreed.encode()).hexdigest() != told["was"]:
                return Response(
                    {"detail": "NetBox looked at this switch again meanwhile."},
                    status.HTTP_409_CONFLICT,
                )
            row.agreed, row.pushed = told["agreed"], timezone.now()
            row.counting = None
            row.digest = ""  # look at its backup again: it may be from after the push already
            row.differences = follow.dated(told["differences"], row.differences, {"read": row.pushed})
            row.save()
        return Response({"agreed": row.agreed})
