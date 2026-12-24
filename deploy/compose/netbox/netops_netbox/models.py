"""Endpoint: one row per MAC address with its current switch port. History stays in Netdisco; moves are in NetBox's
change log. Written only by the sync, never by hand, and not copied into branches (plugins.py `exempt_models`)."""

from dcim.fields import MACAddressField
from django.db import models
from ipam.fields import IPAddressField
from netbox.models import NetBoxModel
from utilities.choices import ChoiceSet

from netops_inventory import endpoints


class EndpointStatusChoices(ChoiceSet):
    ACTIVE = endpoints.ACTIVE
    MISSING = endpoints.MISSING
    STALE = endpoints.STALE
    CHOICES = [
        (ACTIVE, "Active", "green"),
        (MISSING, "Missing", "red"),
        (STALE, "Switch not answering", "orange"),
    ]


class EndpointKindChoices(ChoiceSet):
    CAMERA = "camera"
    OTHER = "other"
    CHOICES = [(CAMERA, "Camera", "blue"), (OTHER, "Other", "gray")]


class Endpoint(NetBoxModel):
    mac = MACAddressField(verbose_name="MAC address", unique=True)
    # Every notation of `mac`, so the normal search bar finds aabb.ccdd.eeff as well as aa:bb:cc:dd:ee:ff.
    formats = models.CharField(verbose_name="MAC address", max_length=80, editable=False)
    status = models.CharField(
        max_length=20, choices=EndpointStatusChoices, default=EndpointStatusChoices.ACTIVE
    )
    kind = models.CharField(
        max_length=20, choices=EndpointKindChoices, default=EndpointKindChoices.OTHER
    )
    # Names as the switch reports them; the links below are empty when NetBox does not have that device or port.
    switch = models.CharField(max_length=64)
    port = models.CharField(max_length=64)
    device = models.ForeignKey(
        "dcim.Device", models.SET_NULL, null=True, blank=True, related_name="netops_endpoints"
    )
    interface = models.ForeignKey(
        "dcim.Interface", models.SET_NULL, null=True, blank=True, related_name="netops_endpoints"
    )
    vlan = models.PositiveIntegerField(verbose_name="VLAN", null=True, blank=True)
    ip = IPAddressField(verbose_name="IP address", null=True, blank=True)
    hostname = models.CharField(max_length=255, blank=True)
    # What it is, as the access control system (ClearPass) says; empty when none is connected or it does not know.
    category = models.CharField(verbose_name="Type", max_length=64, blank=True)
    maker = models.CharField(max_length=64, blank=True)
    product = models.CharField(max_length=128, blank=True)
    access = models.CharField(verbose_name="NAC status", max_length=32, blank=True)
    # The inventory record of a known camera.
    asset = models.ForeignKey("dcim.Device", models.SET_NULL, null=True, blank=True, related_name="+")
    first_seen = models.DateTimeField()
    since = models.DateTimeField(verbose_name="On this port since")
    moved = models.DateTimeField(verbose_name="Last moved", null=True, blank=True)
    missing_since = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("mac",)
        verbose_name = "endpoint"
        indexes = [
            models.Index(fields=("switch", "port")),
            models.Index(fields=("kind", "status")),
            models.Index(fields=("first_seen",)),
            models.Index(fields=("moved",)),
        ]

    def __str__(self):
        return f"{self.mac} on {self.switch} {self.port}"

    def save(self, *args, **kwargs):
        self.formats = endpoints.formats(endpoints.normalize(self.mac))
        super().save(*args, **kwargs)

    def get_status_color(self):
        return EndpointStatusChoices.colors.get(self.status)

    def get_kind_color(self):
        return EndpointKindChoices.colors.get(self.kind)


class SwitchPorts(models.Model):
    """What a switch's ports and VLANs were when NetBox last looked at its configuration (follow.py)."""

    device = models.OneToOneField(
        "dcim.Device", models.CASCADE, primary_key=True, related_name="netops_ports", serialize=False
    )
    digest = models.CharField(max_length=64, blank=True)  # of that configuration; "" = look again
    seen = models.JSONField(default=dict)  # {"ports": {name: values}, "vlans": {vid: name}}
