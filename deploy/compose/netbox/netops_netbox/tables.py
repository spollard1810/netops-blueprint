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
    observed = columns.DateTimeColumn()
    collected = columns.DateTimeColumn()
    nac_state = tables.Column(verbose_name="Type evidence", orderable=False)
    nac_collected = columns.DateTimeColumn()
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
            "source",
            "observed",
            "collected",
            "basis",
            "nac_source",
            "nac_state",
            "nac_reported",
            "nac_collected",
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
            "observed",
        )

    # A value that is only the last known one says so, on screen and in an export.
    def render_ip(self, record):
        return record.shown_ip

    def render_hostname(self, record):
        return record.shown_hostname

    def render_category(self, record):
        return record.shown_category

    def render_maker(self, record):
        return record.shown_maker

    def render_product(self, record):
        return record.shown_product

    def render_access(self, record):
        return record.shown_access

    value_ip, value_hostname, value_category = render_ip, render_hostname, render_category
    value_maker, value_product, value_access = render_maker, render_product, render_access

    # Fall back to the reported name when NetBox does not have the switch or port.
    def render_device(self, value, record):
        return value or record.switch

    def render_interface(self, value, record):
        return value or record.port
