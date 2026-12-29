"""Endpoint: one row per MAC address with its current switch port. History stays in Netdisco; moves are in NetBox's
change log. Written only by the sync, never by hand, and not copied into branches (plugins.py `exempt_models`).

Each row says where its values come from and how old they are. What a source did not report stays empty, and a value
that is only the last known one is never shown as current."""

from datetime import timedelta

from dcim.fields import MACAddressField
from django.core.cache import cache
from django.db import models
from django.utils import timezone
from ipam.fields import IPAddressField
from netbox.models import NetBoxModel
from utilities.choices import ChoiceSet
from utilities.querysets import RestrictedQuerySet

from netops_inventory import endpoints

READ = "netops-endpoints-read"  # in the cache while the last good read of the location source is recent enough
# What the syslog receiver keeps: after this long nothing says that a type still holds.
NAC_AGE = timedelta(days=1)
NAC_FIELDS = endpoints.IDENTITY[1:]
CURRENT = (endpoints.ACTIVE, endpoints.INFERRED, endpoints.CONFLICT)  # statuses that claim to know now


class EndpointStatusChoices(ChoiceSet):
    ACTIVE = endpoints.ACTIVE
    MISSING = endpoints.MISSING
    STALE = endpoints.STALE
    CONFLICT = endpoints.CONFLICT
    INFERRED = endpoints.INFERRED
    CHOICES = [
        (ACTIVE, "Active", "green"),
        (INFERRED, "Inferred location", "blue"),
        (CONFLICT, "Conflicting sightings", "yellow"),
        (MISSING, "Missing", "red"),
        (STALE, "Switch not answering", "orange"),
    ]


class EndpointKindChoices(ChoiceSet):
    CAMERA = "camera"
    OTHER = "other"
    CHOICES = [(CAMERA, "Camera", "blue"), (OTHER, "Other", "gray")]


def _shown(name):
    return property(lambda endpoint: endpoint.shown(name))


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
    # The location's source, its own time for the sighting, and when NetBox first read that sighting.
    source = models.CharField(max_length=32, blank=True)
    observed = models.DateTimeField(null=True, blank=True)
    collected = models.DateTimeField(null=True, blank=True)
    basis = models.CharField(verbose_name="Confidence basis", max_length=255, blank=True)
    retained = models.CharField(
        max_length=32, blank=True
    )  # of ip and hostname: not in the latest reading
    # The same for the type: the source's own time (as written, it names no zone) and when its message arrived.
    nac_source = models.CharField(verbose_name="Type source", max_length=32, blank=True)
    nac_reported = models.CharField(verbose_name="Type source's time", max_length=32, blank=True)
    nac_collected = models.DateTimeField(verbose_name="Type received", null=True, blank=True)
    nac_retained = models.CharField(max_length=64, blank=True)  # not in the newest message about it
    nac_stale = models.BooleanField(default=False)  # the source no longer has anything about it

    shown_ip = _shown("ip")
    shown_hostname = _shown("hostname")
    shown_category = _shown("category")
    shown_maker = _shown("maker")
    shown_product = _shown("product")
    shown_access = _shown("access")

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

    @property
    def confirmed(self):
        """False when the status claims to know where it is now, but the source has not been read lately: also when
        nothing runs the sync any more."""
        return self.status not in CURRENT or bool(cache.get(READ))

    def get_status_display(self):
        if not self.confirmed:
            return "Not confirmed"
        return dict(EndpointStatusChoices).get(self.status, self.status)

    def get_status_color(self):
        return EndpointStatusChoices.colors.get(self.status) if self.confirmed else "orange"

    @property
    def nac_state(self):
        """ "" without a type; else "current", "stale" or "unrecorded" (when it was received is not known)."""
        if not any(getattr(self, name) for name in NAC_FIELDS):
            return ""
        if self.nac_stale:
            return "stale"
        if not self.nac_collected:
            return "unrecorded"
        return "stale" if timezone.now() - self.nac_collected > NAC_AGE else "current"

    def _doubt(self, name):
        """Why a stored value is not what its source says now; "" when it is."""
        if name not in NAC_FIELDS:
            return "last known" if name in self.retained.split(",") else ""
        state = self.nac_state
        if state != "current":
            return "age not recorded" if state == "unrecorded" else state
        return "earlier message" if name in self.nac_retained.split(",") else ""

    def fresh(self, name):
        """The value only if its source says so now, else ""."""
        return "" if self._doubt(name) else getattr(self, name)

    def shown(self, name):
        """The value for people, marked when it is not what its source says now."""
        value = getattr(self, name)
        doubt = self._doubt(name)
        return f"{value} ({doubt})" if doubt and value not in (None, "") else value

    def get_kind_color(self):
        return EndpointKindChoices.colors.get(self.kind)


class SwitchPorts(models.Model):
    """What a switch's ports and VLANs were when NetBox last looked at its configuration, and for a switch NetBox pushes to
    how that differs from what NetBox says (follow.py)."""

    objects = RestrictedQuerySet.as_manager()

    device = models.OneToOneField(
        "dcim.Device", models.CASCADE, primary_key=True, related_name="netops_ports", serialize=False
    )
    digest = models.CharField(max_length=64, blank=True)  # of that configuration; "" = look again
    seen = models.JSONField(default=dict)  # {"ports": {name: values}, "vlans": {vid: name}}
    # The lines NetBox pushes, as the switch and NetBox had them when they were last the same (sections.settle).
    agreed = models.TextField(blank=True, default="")
    # Where they differ (sections.compare), with when and by whom: [{on, state, switch, netbox, since, by}]
    differences = models.JSONField(blank=True, default=list)
    # {first line of a port or VLAN: the merge that changed it in NetBox last (preview.merge_of)}, branch None: one was undone
    merges = models.JSONField(blank=True, default=dict)
    # {branch: {first line: [what it said about it before, and since then]}}: what accepting changes made on the switch put into it
    accepted = models.JSONField(blank=True, default=dict)
    # {branch: {"undo": bool, "was": what NetBox said before, "at": when it began}} while one is merged or undone, until follow.py noted what changed
    under_way = models.JSONField(blank=True, default=dict)
    problem = models.CharField(
        max_length=300, blank=True, default=""
    )  # why its newest backup is of no use
    pushed = models.DateTimeField(null=True, blank=True)  # when a push last told what the switch has
    # A push began and has not told how it ended: until then the switch may put its old configuration back by itself
    counting = models.DateTimeField(null=True, blank=True)
