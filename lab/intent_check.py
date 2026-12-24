"""Push safety inside a throwaway NetBox: `manage.py shell < lab/intent_check.py`. Never on a database in use.

What only a real NetBox can show: which edits are refused outside a branch, that a merged baseline tag brings the buttons,
and that the preview knows a switch's documented uplinks. The rules themselves: tests/test_intent.py.
"""

from core.models import DataFile, DataSource
from dcim.models import Cable, Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.contrib.auth import get_user_model
from extras.models import ConfigTemplate, Tag
from ipam.models import IPAddress
from netops_netbox import device_list, preview, sections
from netops_netbox.template_content import DeviceButtons
from utilities.exceptions import AbortRequest

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")

STANDARD = {
    "order": ["interfaces"],
    "push": ["interfaces"],
    "blocks": {
        "interfaces": {
            "owns": r"^interface GigabitEthernet\d",
            "children": r"^\s+(?:description |shutdown$)",
        }
    },
}
RUNNING = "hostname access-1\ninterface GigabitEthernet1\n description core\ninterface GigabitEthernet2\n description desk\n"
TEMPLATE = """{% for i in device.interfaces.all() if not i.mgmt_only %}
interface {{ i.name }}
{% if i.description %} description {{ i.description }}
{% endif %}{% if not i.enabled %} shutdown
{% endif %}{% endfor %}"""


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")


def refused(change):
    try:
        change()
    except AbortRequest:
        return True
    return False


site = Site.objects.create(name="Harbor", slug="harbor")
role = DeviceRole.objects.create(name="Access", slug="access")
maker = Manufacturer.objects.create(name="Cisco", slug="cisco")
kind = DeviceType.objects.create(manufacturer=maker, model="C9300", slug="c9300")
platform = Platform.objects.create(
    name="IOS",
    slug="ios",
    config_template=ConfigTemplate.objects.create(name="Standard", template_code=TEMPLATE),
)


def switch(name):
    item = Device.objects.create(
        name=name,
        site=site,
        role=role,
        device_type=kind,
        platform=platform,
        local_context_data={"standard": STANDARD},
    )
    return item, [
        Interface.objects.create(device=item, name=f"GigabitEthernet{n}", type="1000base-t")
        for n in (1, 2)
    ]


access, (up, desk) = switch("access-1")
core, (down, _) = switch("core-1")
Cable(a_terminations=[up], b_terminations=[down]).save()
IPAddress.objects.create(address="192.0.2.10/24")

for field, value in (
    ("name", "GigabitEthernet9"),
    ("mgmt_only", True),
    ("enabled", False),
    ("description", "x"),
):
    port = Interface.objects.get(pk=desk.pk)
    port.snapshot()
    setattr(port, field, value)
    expect(f"{field} of a port is refused outside a branch", refused(port.save), True)
port = Interface.objects.get(pk=desk.pk)
port.snapshot()
port.label = "outlet 12"
expect("other fields are free", refused(port.save), False)

expect("documented uplinks", device_list.uplinks([access.pk]), {access.pk: {"GigabitEthernet1"}})

# As the merge of a branch would leave them.
Interface.objects.filter(pk=desk.pk).update(description="desk 12")
Interface.objects.filter(pk=up.pk).update(description="core")
source = DataSource.objects.create(name="Observed", type="local", source_url="/nowhere")
DataFile.objects.create(
    source=source,
    path="configs/access-1.cfg",
    data=RUNNING.encode(),
    size=len(RUNNING),
    hash="0" * 64,
    last_updated="2026-01-01T00:00Z",
)
access.refresh_from_db()
found = preview.preview(access, "Observed")
expect(
    "the preview shows the lines",
    found.get("send"),
    "interface GigabitEthernet2\n   description desk 12\n",
)
Interface.objects.filter(pk=up.pk).update(enabled=False)
access = Device.objects.get(pk=access.pk)
found = preview.preview(access, "Observed")
expect(
    "the preview refuses to close the uplink",
    "GigabitEthernet1 may be the way" in found.get("error", ""),
    True,
)

admin = get_user_model().objects.create_superuser("check", "check@example.org", "x")


def buttons(device):
    html = str(
        DeviceButtons({"object": device, "request": type("Request", (), {"user": admin})()}).buttons()
    )
    return [label for label in ("Branch preview", "Plan push", ">Push<") if label in html]


expect("no buttons before a baseline", buttons(access), [])
access.tags.add(Tag.objects.create(name=sections.MANAGED, slug=sections.MANAGED))
expect("buttons after it", buttons(access), ["Branch preview", "Plan push", ">Push<"])
print("INTENT PASSED")
