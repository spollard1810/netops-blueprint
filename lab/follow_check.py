"""NetBox observes switch changes without adopting them. `manage.py shell < lab/follow_check.py` on an empty lab only.

Also here because only a real NetBox can show them: the standard's template picking its files, contexts that follow a
merge, and the start page.
"""

import json
import os
import tempfile
from pathlib import Path
from uuid import uuid4

from core.models import DataFile, DataSource, Job, ObjectType
from dcim.models import (
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    Manufacturer,
    Platform,
    Site,
    VirtualChassis,
)
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client
from django.utils import timezone
from extras.models import ConfigContext, ConfigTemplate, CustomField, CustomFieldChoiceSet, ScriptModule
from ipam.models import VLAN, IPAddress, Role
from netops_netbox import compliance, follow, guard, home, jobs
from netops_netbox.models import SwitchPorts
from rest_framework.test import APIClient
from users.models import Token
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
        data_path=path,  # as NetBox itself notes it for what comes through a form or the API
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
    return follow.run()[0].get("access-1")


def observed_port(item):
    return SwitchPorts.objects.get(device=switch).seen["ports"][item.name]


names = [item.name for item in (one, two, three)]
expect(
    "first read reports, never adopts",
    read(CONFIG),
    {"ports": names, "vlans": ["10", "20"], "no_longer_seen": []},
)
expect("observed access VLAN", observed_port(one)["untagged"], 10)
expect("observed trunk", observed_port(two)["tagged"], [10, 20])
expect("observed shutdown", observed_port(three)["enabled"], False)
expect("no site VLAN created", VLAN.objects.count(), 0)
expect(
    "interface intent untouched",
    list(switch.interfaces.values_list("description", "enabled", "mode")),
    [("", True, None)] * 3,
)
expect("unchanged observation", follow.run(), ({}, {}))
# Seed previously reviewed intent in the isolated fixture, as in intent_check.py.
VLAN.objects.bulk_create(
    [VLAN(site=site, vid=10, name="users"), VLAN(site=site, vid=20, name="cameras")]
)
Interface.objects.filter(pk=one.pk).update(description="desk 12")
desk = CONFIG.replace("desk 12", "desk 14")
expect("CLI drift reported", read(desk)["ports"], [one.name])
one.refresh_from_db()
expect("CLI drift cannot overwrite intent", one.description, "desk 12")
expect("observation stays separate", observed_port(one)["description"], "desk 14")
more = desk.replace("name users", "name staff") + "interface GigabitEthernet1/0/4\n description new\n"
expect(
    "new port and renamed VLAN reported",
    read(more),
    {"ports": ["GigabitEthernet1/0/4"], "vlans": ["10"], "no_longer_seen": []},
)
expect("unchanged VLAN name", VLAN.objects.get(vid=10).name, "users")
expect("observing an unknown interface does not create it", switch.interfaces.count(), 3)
# access-1 sorts first: its unusable backup must not keep access-2 from being read.
second = Device.objects.create(name="access-2", site=site, role=role, device_type=kind, platform=ios)
LOBBY = "hostname access-2\ninterface GigabitEthernet1/0/1\n description lobby\n"
put(observed, "configs/access-1.cfg", "hostname access-1\n")
put(observed, "configs/access-2.cfg", LOBBY)
done, failed = follow.run()
expect("a later device is still observed", done["access-2"]["ports"], ["GigabitEthernet1/0/1"])
expect("the empty backup is reported", failed, {"access-1": "no ports in this backup"})
expect("the last good observation survives", observed_port(one)["description"], "desk 14")
job = Job.objects.create(name=jobs.SwitchChanges.name, job_id=uuid4())
jobs.SwitchChanges.handle(job)
job.refresh_from_db()
expect(
    "the job fails and names the switch",
    (job.status, "access-1: not observed" in str(job.log_entries)),
    ("failed", True),
)
put(observed, "configs/access-1.cfg", more)
expect("a restored backup clears the failure", follow.run(), ({}, {}))

# Two devices of one name: a backup cannot say which it is from, unless only one of them is active.
annex = Site.objects.create(name="Annex", slug="annex")
twin = Device.objects.create(name="access-2", site=annex, role=role, device_type=kind, platform=ios)
put(observed, "configs/access-2.cfg", LOBBY.replace("lobby", "dock"))
expect(
    "neither twin gets the backup", follow.run(), ({}, {"access-2": "several devices have this name"})
)
expect("no observation is made up", SwitchPorts.objects.filter(device=twin).exists(), False)
Device.objects.filter(pk=twin.pk).update(status="offline")
expect("the active one gets it", list(follow.run()[0]), ["access-2"])
expect(
    "on the right record",
    SwitchPorts.objects.get(device=second).seen["ports"]["GigabitEthernet1/0/1"]["description"],
    "dock",
)
twin.delete()
second.delete()
annex.delete()

started = ConfigTemplate.objects.create(
    name="Starting configuration",
    data_source=standards,
    data_file=DataFile.objects.get(path="standards/start.j2"),
)
started.sync(save=True)
new = Device.objects.create(
    name="access-3", site=site, role=role, device_type=kind, platform=ios, status="planned"
)
svi = Interface.objects.create(device=new, name="Vlan99", type="virtual")
new.primary_ip4 = IPAddress.objects.create(address="10.0.2.130/32", assigned_object=svi)
new.save()
script = ScriptModule.objects.get(file_path="netops.py").module_scripts["StartingConfiguration"]()


def starting(device):
    text = script.run({"device": Device.objects.get(pk=device.pk)}, True)
    return text or script.messages[-1]["message"]


expect(
    "a switch with a backup gets no starting configuration", "a backup of it" in starting(switch), True
)
Device.objects.filter(pk=switch.pk).update(name=switch.name.upper())
expect("nor when somebody writes its name in capitals", "a backup of it" in starting(switch), True)
Device.objects.filter(pk=switch.pk).update(name=switch.name)
expect("nor does an address without its network", "enter it with its mask" in starting(new), True)
IPAddress.objects.filter(pk=new.primary_ip4.pk).update(address="10.0.2.130/25")
expect("nor do the values of the examples", "examples" in starting(new), True)
shipped = ConfigContext.objects.get(name="global").data
values = json.dumps(shipped).replace("192.0.2.", "10.0.2.")
values = values.replace("example.internal", "lab.test").replace("network-lab", "noc")
ConfigContext.objects.filter(name="global").update(data=json.loads(values))
text = starting(new)
ConfigContext.objects.filter(name="global").update(data=shipped)
for line in (
    "interface Vlan99\n ip address 10.0.2.130 255.255.255.128\n no shutdown\nip default-gateway 10.0.2.129\n",
    "username localadmin privilege 15 secret <secret local-admin>\n",
    "\nntp server 10.0.2.10\n",
    "\nvlan 10\n name users\n",
):
    expect(f"the starting configuration has {line.split(chr(10))[0] or line!r}", line in text, True)

connecting = ConfigTemplate.objects.create(
    name="Connect a switch",
    data_source=standards,
    data_file=DataFile.objects.get(path="standards/connect.j2"),
)
connecting.sync(save=True)
script = ScriptModule.objects.get(file_path="netops.py").module_scripts["ConnectSwitch"]()
asked = {"kind": "ios", "what": "add", "vrf": "", "server": "", "user": "netops-snmp"}
expect(
    "the address of the examples is not this platform",
    (script.run(asked, True), "is not the address" in script.messages[-1]["message"]),
    ("", True),
)
asked["server"] = "10.0.2.50"
text = script.run(asked, True)
for line in (
    "ip access-list standard NETOPS-SNMP\n permit host 10.0.2.50\n",
    "\nlogging host 10.0.2.50\n",
    "v3 auth sha <secret snmp-auth> priv aes 128 <secret snmp-priv>\n",
):
    expect(f"the lines to connect a switch have {line.split(chr(10))[0] or line!r}", line in text, True)
gone = script.run(asked | {"what": "remove"}, True)
expect("and can be taken away", "\nno logging host 10.0.2.50\n" in gone and "secret" not in gone, True)
admin = get_user_model().objects.create_superuser("connects")
token = Token.objects.create(
    version=2, user=admin, write_enabled=True
)  # NetBox renders by API only for a token
client = APIClient()
client.force_authenticate(admin, token)
answer = client.post(
    f"/api/extras/config-templates/{connecting.pk}/render/",
    {"kind": "ios", "part": "add", "server": "10.0.2.50", "vrf": "", "user": "netops-snmp"},
    format="json",
)
expect(
    "setup.sh connect-config gets the same",
    (answer.status_code, answer.data.get("content")),
    (200, text),
)

choices = CustomFieldChoiceSet.objects.create(name="t", extra_choices=[["dot1x", "x"], ["edge", "x"]])
field = CustomField.objects.create(name="port_template", type="select", choice_set=choices)
field.object_types.set([ObjectType.objects.get_for_model(Interface)])
VLAN.objects.filter(vid=20).update(role=Role.objects.create(name="Voice", slug="voice"))
device = Device.objects.get(pk=switch.pk)
known = follow.templates(device, device.get_config_context())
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
read(desk)
expect("a matching template is evidence", observed_port(one)["template"], "dot1x")
expect(
    "neither exact nor partial matches assign templates", (assigned(one), assigned(three)), (None, None)
)
put(standards, "standards/ports/ios/dot1x.j2", " mab\n")
follow.run()
expect(
    "template changes reclassify evidence only",
    (observed_port(one)["template"], assigned(one)),
    (None, None),
)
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
# From the import to a push: the state follows what answers (states.py).
from datetime import timedelta  # noqa: E402

from netops_netbox import states  # noqa: E402

(settings / "onboarding.yml").write_text("management_networks: [192.0.2.0/24]\n")
expect("without the field nothing happens", states.run()[:2], ({}, 0))
choices = CustomFieldChoiceSet.objects.create(
    name="NetOps - state", extra_choices=[[name, f"Label {name}"] for name in states.states.STATES]
)
field = CustomField.objects.create(name="netops_state", type="select", choice_set=choices)
field.object_types.set([ObjectType.objects.get_for_model(Device)])
DataFile.objects.filter(source=observed, path__startswith="facts/").delete()
new = Device.objects.create(name="new-1", site=site, role=role, device_type=kind, platform=ios)
port = Interface.objects.create(device=new, name="Vlan1", type="virtual")
new.primary_ip4 = IPAddress.objects.create(address="192.0.2.77/24", assigned_object=port)
new.save()
Device.objects.filter(pk=new.pk).update(custom_field_data={"firmware": "1.2"})
panel = Device.objects.create(
    name="panel",
    site=site,
    role=DeviceRole.objects.create(name="Camera", slug="camera"),
    device_type=kind,
)
answers = {}
states._answers = lambda: dict(answers)
long_ago = timezone.now() - timedelta(days=9)
Device.objects.filter(name__in=("new-1", "access-1")).update(created=long_ago)


def working(*sources):
    for source in ("Netdisco", "Oxidized"):
        cache.delete(f"netops-state-since-{source}")
        if source in sources:
            cache.set(f"netops-state-since-{source}", long_ago, None)


def state(item=new):
    return Device.objects.get(pk=item.pk).custom_field_data.get("netops_state")


def fact(name, when):
    put(
        observed, f"facts/{name}.yml", f"device: {name}\nread: '{when.isoformat(timespec='seconds')}'\n"
    )


def device_page(item=new):
    return client.get(item.get_absolute_url(), secure=True).content.decode()


states.run()
expect("an imported switch", state(), "pre_config")
expect("another field stays", Device.objects.get(pk=new.pk).custom_field_data["firmware"], "1.2")
expect("a camera has none", state(panel), None)
expect("a second run changes nothing", states.run()[1], 0)
html = device_page()
for wanted in ("Label pre_config", "has not answered yet", "kind=ios", "Baseline merged"):
    expect(f"its page shows: {wanted}", wanted in html, True)
expect("a camera's page has no such card", "NetOps state</h2>" in device_page(panel), False)
answers["192.0.2.77"] = timezone.now()
states.run()
expect("SNMP answers", state(), "partial")
expect("the page names what is missing", "no new configuration of it" in device_page(), True)
fact("new-1", timezone.now())
states.run()
expect("and it is backed up", state(), "netops_ready")
expect("no lines to paste any more", "kind=ios" in device_page(), False)
listed = client.get(
    "/dcim/devices/?status=active&cf_netops_state=netops_ready", secure=True
).content.decode()
expect(
    "the list of devices can be narrowed to it",
    ("new-1" in listed, "access-1" in listed),
    (True, False),
)
html = client.get("/plugins/netops/", secure=True).content.decode()
expect("the start page counts and links", "cf_netops_state=netops_ready" in html, True)
fact("new-1", timezone.now() - timedelta(days=4))
working("Netdisco", "Oxidized")
problems = states.run()[2]
expect(
    "nobody was read: the collector's fault, the state stays",
    (len(problems), "Oxidized" in problems[0], state()),
    (1, True, "netops_ready"),
)
fact("access-1", timezone.now())
expect(
    "it is back, and has not read every switch yet", (states.run()[2], state()), ([], "netops_ready")
)
working("Netdisco", "Oxidized")
states.run()
expect("only this one is silent", state(), "no_answer")
expect("the page says which of the two is missing", "no new configuration of it" in device_page(), True)

# Netdisco stops: its last readings lie minutes apart, and pass the limit one after another.
crowd, start = [], timezone.now()
for number in range(6):
    item = Device.objects.create(
        name=f"crowd-{number}", site=site, role=role, device_type=kind, platform=ios
    )
    there = Interface.objects.create(device=item, name="Vlan1", type="virtual")
    item.primary_ip4 = IPAddress.objects.create(
        address=f"192.0.2.{100 + number}/24", assigned_object=there
    )
    item.save()
    crowd.append(item)
    answers[f"192.0.2.{100 + number}"] = start - timedelta(minutes=number * 2)
    fact(item.name, start)
Device.objects.filter(name__startswith="crowd-").update(created=long_ago)
states.run()
seen = set()
for minutes in range(0, 20, 3):
    later = start + timedelta(hours=50, minutes=minutes - 12)
    for item in crowd:
        fact(item.name, later)
    working("Netdisco", "Oxidized")
    states.run(later)
    seen |= {state(item) for item in crowd}
expect("an outage of Netdisco makes no switch silent", seen, {"netops_ready"})
answers["192.0.2.100"] = later
states.run(later)
expect(
    "a kept state says that it is only the last known one",
    "last known state: Netdisco" in states.next_step("netops_ready", {"backup": timezone.now()}),
    True,
)
expect("nor does its return", {state(item) for item in crowd}, {"netops_ready"})
answers.clear()
states.run(later)
expect("nor an empty database", {state(item) for item in crowd}, {"netops_ready"})
states._answers = lambda: None
Device.objects.filter(pk=crowd[0].pk).update(custom_field_data={})
states.run(later)
expect("without Netdisco the backup decides", state(crowd[0]), "netops_ready")
expect("and the page says so", "Netdisco is not used" in device_page(crowd[0]), True)
states._answers = lambda: dict(answers)

# Another one takes over name and address; a second one of that name is out of use; members of a stack.
now = timezone.now()
answers["192.0.2.101"] = now
for item in crowd:
    fact(item.name, now)
Device.objects.filter(pk=crowd[1].pk).update(created=now + timedelta(seconds=1), custom_field_data={})
answers["192.0.2.102"] = now
other = Site.objects.create(name="Store", slug="store")
Device.objects.create(
    name="crowd-2", site=other, role=role, device_type=kind, platform=ios, status="decommissioning"
)
stack = VirtualChassis.objects.create(name="stack", master=crowd[3])
Device.objects.filter(pk=crowd[3].pk).update(virtual_chassis=stack, vc_position=1)
member = Device.objects.create(
    name="crowd-3-2",
    site=site,
    role=role,
    device_type=kind,
    platform=ios,
    virtual_chassis=stack,
    vc_position=2,
)
states.run()
expect("the predecessor's readings do not count", state(crowd[1]), "pre_config")
expect("a namesake out of use", "Nothing contacts it" in device_page(crowd[2]), False)
expect("the master has a state, a member none", (state(crowd[3]) is None, state(member)), (False, None))
expect("no card on a member's page", "NetOps state</h2>" in device_page(member), False)
Device.objects.filter(pk=crowd[2].pk).update(
    platform=Platform.objects.get_or_create(slug="nxos", defaults={"name": "NX-OS"})[0]
)
states.run()
expect(
    "no advice to push where there is none", "does not push to this kind" in device_page(crowd[2]), True
)
cache.clear()
expect(
    "without its times the page guesses nothing", "has not looked at it lately" in device_page(), True
)
working("Netdisco", "Oxidized")
answers["192.0.2.77"] = timezone.now()
fact("access-1", timezone.now())
states.run()
expect("its page asks for no lines", "kind=ios" in device_page(), False)
new.refresh_from_db()
new.primary_ip4 = None
new.save()
states.run()
expect("the page says why nothing contacts it", "no primary IP" in device_page(), True)
Device.objects.filter(pk=new.pk).update(status="decommissioning")
states.run()
expect("one out of use has no state", state(), None)
print("FOLLOW PASSED")
