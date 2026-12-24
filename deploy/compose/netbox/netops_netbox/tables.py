import django_tables2 as tables
from netbox.tables import NetBoxTable, columns

from .models import Endpoint


class EndpointTable(NetBoxTable):
    mac = tables.Column(linkify=True)
    status = columns.ChoiceFieldColumn()
    kind = columns.ChoiceFieldColumn()
    device = tables.Column(verbose_name="Switch", linkify=True, empty_values=())
    interface = tables.Column(verbose_name="Port", linkify=True, empty_values=(), order_by=("port",))
    site = tables.Column(accessor="device__site", linkify=True, orderable=False)
    asset = tables.Column(verbose_name="Camera", linkify=True)
    since = columns.DateTimeColumn()
    moved = columns.DateTimeColumn()
    first_seen = columns.DateTimeColumn()
    missing_since = columns.DateTimeColumn()
    # The sync owns every field, so there is nothing to edit.
    actions = columns.ActionsColumn(actions=("changelog",))

    class Meta(NetBoxTable.Meta):
        model = Endpoint
        fields = (
            "pk",
            "id",
            "mac",
            "status",
            "kind",
            "device",
            "interface",
            "site",
            "vlan",
            "ip",
            "hostname",
            "category",
            "maker",
            "product",
            "access",
            "asset",
            "since",
            "moved",
            "first_seen",
            "missing_since",
        )
        default_columns = (
            "mac",
            "status",
            "device",
            "interface",
            "vlan",
            "ip",
            "hostname",
            "category",
            "asset",
            "since",
            "moved",
        )

    # Fall back to the reported name when NetBox does not have the switch or port.
    def render_device(self, value, record):
        return value or record.switch

    def render_interface(self, value, record):
        return value or record.port
