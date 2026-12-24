"""NetBox follows the switches, inside a throwaway NetBox: `manage.py shell < lab/follow_check.py`. Never on one in use.

Also here because only a real NetBox can show them: the standard's template picking its files, contexts that follow a
merge, and the start page.
"""

import os
import tempfile
from pathlib import Path

from core.models import DataFile, DataSource, ObjectChange, ObjectType
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from extras.models import ConfigContext, ConfigTemplate, CustomField, CustomFieldChoiceSet, ScriptModule
from ipam.models import VLAN, IPAddress, Role
from netops_netbox import compliance, follow, guard, home, sections
from utilities.exceptions import AbortRequest

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")
ROOT = Path(os.environ["REPO"], "tests/example")


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label)


def put(source, path, text):
    values = {"data": text.encode(), "size": len(text), "last_updated": timezone.now()}
    values["hash"] = f"{abs(hash(text)):064d}"[:64]
    return DataFile.objects.update_or_create(source=source, path=path, defaults=values)[0]


standards = DataSource.objects.create(name="Standards", type="local", source_url="/nowhere")
observed = DataSource.objects.create(name="Observed state", type="local", source_url="/nowhere")
for file in (ROOT / "standards").rglob("*.*"):
    put(standards, file.relative_to(ROOT).as_posix(), file.read_text(encoding="utf-8"))
template = ConfigTemplate.objects.create(
    name="Configuration standard",
    data_source=standards,
    data_file=DataFile.objects.get(path="standards/root.j2"),
)
template.sync(save=True)
site = Site.objects.create(name="Harbor", slug="harbor")
role = DeviceRole.objects.create(name="Access", slug="access")
maker = Manufacturer.objects.create(name="Cisco", slug="cisco")
kind = DeviceType.objects.create(
    manufacturer=maker, model="Catalyst 2960X-48FPD-L", slug="x", part_number="WS-C2960X-48FPD-L"
)
ios = Platform.objects.create(name="ios", slug="ios", config_template=template)
for name, path, weight, platform in (
    ("global", "standards/contexts/global.yml", 1000, None),
    ("ios", "standards/platforms/ios.yml", 2000, ios),
):
    context = ConfigContext.objects.create(
        name=name,
        weight=weight,
        data_source=standards,
        data_file=DataFile.objects.get(path=path),
        data={},
    )
    if platform:
        context.platforms.add(platform)
    ConfigContext.objects.filter(pk=context.pk).update(data={}, data_synced=None)
expect("contexts take their files' content", compliance.contexts(standards), 2)
expect("and only when it changed", compliance.contexts(standards), 0)

switch = Device.objects.create(name="access-1", site=site, role=role, device_type=kind, platform=ios)
switch = Device.objects.get(pk=switch.pk)
text = template.render({"device": switch, **switch.get_config_context()})
expect("the model's own file is used", "snmp-server chassis-id access-1" in text, True)
kind.part_number = "C9300-48P"
kind.save()
switch = Device.objects.get(pk=switch.pk)
text = template.render({"device": switch, **switch.get_config_context()})
expect("another model takes the general one", "chassis-id" in text, False)
expect("and the rest renders", "ntp server 192.0.2.10" in text, True)

one, two, three = (
    Interface.objects.create(device=switch, name=f"GigabitEthernet1/0/{n}", type="1000base-t")
    for n in (1, 2, 3)
)
CONFIG = """hostname access-1
vlan 10
 name users
vlan 20
 name cameras
interface GigabitEthernet1/0/1
 description desk 12
 switchport access vlan 10
 switchport mode access
interface GigabitEthernet1/0/2
 switchport trunk allowed vlan 10,20
 switchport mode trunk
interface GigabitEthernet1/0/3
 shutdown
"""


def read(text):
    put(observed, "configs/access-1.cfg", text)
    return follow.run().get("access-1")


def port(item):
    return follow._in_netbox(Interface.objects.get(pk=item.pk))


names = [item.name for item in (one, two, three)]
expect("the first look fills NetBox", read(CONFIG), {"taken": names, "kept": []})
expect(
    "an access port",
    port(one),
    follow.EMPTY | {"description": "desk 12", "mode": "access", "untagged": 10},
)
expect("a trunk", (port(two)["mode"], port(two)["tagged"]), ("tagged", [10, 20]))
expect("a closed port", port(three)["enabled"], False)
expect(
    "the site got its VLANs",
    list(VLAN.objects.order_by("vid").values_list("vid", "name")),
    [(10, "users"), (20, "cameras")],
)
other = Device.objects.create(name="access-2", site=site, role=role, device_type=kind, platform=ios)
expect(
    "a found VLAN stays with its switches",
    [sections.site_vlans(other), len(sections.site_vlans(switch))],
    [[], 2],
)
wanted = VLAN.objects.bulk_create([VLAN(site=site, vid=50, name="everywhere")])[0]
expect("one entered in NetBox is for all", sections.site_vlans(other), [wanted])
expect("nothing new, nothing done", follow.run(), {})

desk = CONFIG.replace("desk 12", "desk 14")
expect("a change by hand is taken over", read(desk), {"taken": [one.name], "kept": []})
expect("", port(one)["description"], "desk 14")
log = ObjectChange.objects.filter(user_name=follow.USER_NAME, changed_object_id=one.pk).order_by(
    "-time"
)
expect("and is in the change log", log.first().postchange_data["description"], "desk 14")

# Merged in NetBox, not pushed yet.
Interface.objects.filter(pk=one.pk).update(description="lobby")
later = desk.replace(" shutdown\n", "")
expect("another port changes on the switch", read(later), {"taken": [three.name], "kept": []})
expect("the unpushed change stays", port(one)["description"], "lobby")
expect(
    "changed in both places: NetBox keeps its own and it is reported",
    read(later.replace("desk 14", "desk 15")),
    {"taken": [], "kept": [one.name]},
)
expect("", port(one)["description"], "lobby")
expect("after the push both agree", read(later.replace("desk 14", "lobby")), None)
expect("", port(one)["description"], "lobby")

expect(
    "a renamed VLAN", read(later.replace("desk 14", "lobby").replace("name users", "name staff")), None
)
expect("", VLAN.objects.get(vid=10).name, "staff")
more = later.replace("desk 14", "lobby") + "interface GigabitEthernet1/0/4\n description new\n"
expect("a port NetBox does not have waits", read(more), None)
four = Interface.objects.create(device=switch, name="GigabitEthernet1/0/4", type="other")
expect("until it has it", follow.run()["access-1"]["taken"], [four.name])

started = ConfigTemplate.objects.create(
    name="Starting configuration",
    data_source=standards,
    data_file=DataFile.objects.get(path="standards/start.j2"),
)
started.sync(save=True)
svi = Interface.objects.create(device=switch, name="Vlan99", type="virtual")
switch.primary_ip4 = IPAddress.objects.create(address="192.0.2.130/32", assigned_object=svi)
switch.save()
script = ScriptModule.objects.get(file_path="netops.py").module_scripts["StartingConfiguration"]()
expect(
    "an address without its network", script.run({"device": Device.objects.get(pk=switch.pk)}, True), ""
)
expect("is refused", "enter it with its mask" in script.messages[-1]["message"], True)
IPAddress.objects.filter(pk=switch.primary_ip4.pk).update(address="192.0.2.130/25")
text = script.run({"device": Device.objects.get(pk=switch.pk)}, True)
for line in (
    "interface Vlan99\n ip address 192.0.2.130 255.255.255.128\n no shutdown\nip default-gateway 192.0.2.129\n",
    "username localadmin privilege 15 secret <secret local-admin>\n",
    "\nntp server 192.0.2.10\n",
    "\nvlan 10\n name users\n",
):
    expect(f"the starting configuration has {line.split(chr(10))[0] or line!r}", line in text, True)

choices = CustomFieldChoiceSet.objects.create(name="t", extra_choices=[["dot1x", "x"], ["edge", "x"]])
field = CustomField.objects.create(name="port_template", type="select", choice_set=choices)
field.object_types.set([ObjectType.objects.get_for_model(Interface)])
VLAN.objects.filter(vid=20).update(role=Role.objects.create(name="Voice", slug="voice"))
device = Device.objects.get(pk=switch.pk)
known = follow._templates(device, device.get_config_context())
expect("the templates are read", {"dot1x", "mab", "edge"} <= set(known) and "plain" not in known, True)
expect("the voice VLAN is the site's", "switchport voice vlan 20" in known["dot1x"], True)


def assigned(item):
    return Interface.objects.get(pk=item.pk).custom_field_data.get("port_template")


def with_lines(text, item, lines):
    head = f"interface {item.name}\n"
    return text.replace(head, head + "".join(f" {line}\n" for line in sorted(lines)))


desk = with_lines(
    with_lines(more, one, known["dot1x"]), three, known["edge"] | {"storm-control action trap"}
)
expect(
    "a port with exactly these lines gets the template", read(desk), {"taken": [one.name], "kept": []}
)
expect("", (assigned(one), assigned(three)), ("dot1x", None))
expect(
    "a template that is edited", bool(put(standards, "standards/ports/ios/dot1x.j2", " mab\n")), True
)
expect("does not lose its ports", (follow.run(), assigned(one)), ({}, "dot1x"))
changed = (
    "{% raw %}" + "\n".join(sorted(known["edge"] | {"storm-control action trap"})) + "{% endraw %}"
)
put(standards, "standards/ports/ios/edge.j2", changed)
expect(
    "one that now fits is found without a change on the switch",
    follow.run()["access-1"]["taken"],
    [three.name],
)
expect("", (assigned(one), assigned(three)), ("dot1x", "edge"))
expect("own lines on the switch end it", read(with_lines(desk, one, ["mab eap"]))["taken"], [one.name])
expect("", assigned(one), None)

expect("people still need a branch", guard._on_main(), True)
item = Interface.objects.get(pk=one.pk)
item.snapshot()
item.custom_field_data["port_template"] = "edge"
try:
    item.save()
    raise SystemExit("FAIL a port template was changed outside a branch")
except AbortRequest as why:
    expect("also for a port template", "port template" in str(why), True)

settings = Path(tempfile.mkdtemp())
(settings / "firmware.yml").write_text(
    f"C9300: {{version: 17.12.4, file: image.bin, sha512: {'a' * 128}}}\n"
)
home.device_list.SETTINGS = settings / "onboarding.yml"
Device.objects.filter(pk=switch.pk).update(custom_field_data={"firmware": "17.09.05"})
DeviceType.objects.filter(pk=kind.pk).update(model="C9300-48P")
home.problems = lambda: [("Backup", "the share is full")]
get_user_model().objects.create_superuser("check", "check@example.org", "x")
client = Client(headers={"host": "netbox.netops.internal:8443"})
expect("strangers are sent to the login", client.get("/plugins/netops/").status_code, 302)
client.force_login(get_user_model().objects.get(username="check"))
page = client.get("/plugins/netops/", secure=True)
html = page.content.decode()
expect("the start page opens", page.status_code, 200)
for wanted in (
    "the share is full",
    "New template",
    "Check templates",
    "should be 17.12.4",
    "Change a port or a VLAN",
    "https://gitea.netops.internal:8443/pulls",
):
    expect(f"it shows: {wanted}", wanted in html, True)
print("FOLLOW PASSED")
