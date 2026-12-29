"""The values NetBox gives a switch are the ones the files say. `manage.py shell < lab/contexts_check.py` on an empty lab only.

netops_inventory.contexts applies NetBox's rules to the files of the standard. Whether it does so rightly, only a real NetBox can
say: here the plan of tools/standards.py goes through NetBox's own API, a data source reads the folder, and every switch is
asked for its config context. At the end the switches are compared with the standard: one with values that cannot be rendered,
some that meet it and write it in their own way, and some of a platform that is new.
"""

import json
import os
import re
import tempfile
from io import StringIO
from itertools import groupby, product
from pathlib import Path
from shutil import copytree
from unittest.mock import patch
from uuid import uuid4

from core.jobs import SyncDataSourceJob
from core.models import DataFile, DataSource
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client
from extras.models import ConfigContext, ConfigContextProfile, ConfigTemplate, Script, ScriptModule, Tag
from ipam.models import IPAddress
from netbox_config_diff.models import ConfigCompliance
from netops_netbox import compliance, sections

from netops.standard import draft
from netops_inventory import contexts
from tests.test_contexts import MERGES
from tools import review_setup, standards

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")
folder = tempfile.TemporaryDirectory()
ROOT = Path(folder.name)
copytree(Path(os.environ["REPO"], "tests/example/standards"), ROOT / "standards")


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label)


def write(name, text):
    (ROOT / "standards" / name).write_text(text, encoding="utf-8")


client = Client(headers={"host": "localhost"})
client.force_login(get_user_model().objects.create_superuser("check", password=uuid4().hex))


def ask(method, path, body=None):
    text = "" if body is None else json.dumps(body)
    return client.generic(method, f"/api/{path}", text, content_type="application/json")


def api(method, path, body=None):
    answer = ask(method, path, body)
    if answer.status_code >= 400:
        raise SystemExit(f"FAIL {method} {path} {body}: {answer.status_code} {answer.content[:800]}")
    return answer.json() if answer.content else None


def settle():
    """Carry out the plan until nothing is left; what it still has to say."""
    for _ in range(3):
        calls, notes = standards.plan(standards.load(ROOT), api)
        if not calls:
            return notes
        for call in calls:
            api(*call)
    raise SystemExit(f"FAIL the plan wants to change something again and again: {calls}")


def keep(**options):
    """NetBox keeps the values of every switch, and works out only those a change has emptied. Its worker does this."""
    call_command("rebuild_config_context_cache", stdout=StringIO(), **options)


def compared():
    """{switch: differences} between what NetBox gives each switch and what the files say, however NetBox is asked."""
    files, found = contexts.Contexts(ROOT), {}
    above = {
        kind: contexts.parents(standards.results(api, path))
        for kind, path in (("roles", "dcim/device-roles"), ("platforms", "dcim/platforms"))
    }
    fresh = {
        device.pk: device.render_config_context()
        for device in Device.objects.annotate_config_context_data()
    }
    who = ("platform", "site", "role", "device_type")
    fields = ",".join(("id", "name", "config_context", *who))
    for row in standards.results(api, "dcim/devices", fields=fields):
        device, live = row["name"], row["config_context"]
        merged = files.merged(*(row[key]["slug"] for key in who), parents=above)
        if fresh[row["id"]] != live:
            raise SystemExit(f"FAIL NetBox kept old values of {device}")
        said = contexts.unreviewed(live, merged)
        if bool(said) != ({key: live[key] for key in live.keys() & merged.names} != merged.values):
            raise SystemExit(
                f"FAIL {device}: {said}, but NetBox has {live} and the files say {merged.values}"
            )
        if said:
            found[device] = said
    keep()
    return found


def sync():
    """As a merge starts it: how NetBox's job ended, what it says, and how the data source looks afterwards."""
    job = SyncDataSourceJob.enqueue(instance=source)
    SyncDataSourceJob.handle(job)  # no worker here
    job.refresh_from_db()
    source.refresh_from_db()
    return job.status, "\n".join(row["message"] for row in job.log_entries), source.status


def change(switch, **values):
    """As a person does it: NetBox notices."""
    device = Device.objects.get(pk=switch.pk)
    for name, value in values.items():
        setattr(device, name, value)
    device.save()


for file in (ROOT / "standards/contexts").glob("site-*.yml"):
    file.unlink()  # of the lab
# Roles and platforms below others, on purpose with names before and after that of the one above.
write("contexts/site-harbor.yml", "snmp: {location: Harbor}\nntp: {servers: [192.0.2.71]}\n")
write(
    "contexts/site-pier.yml",
    "ntp: {servers: []}\ndns: {servers: ['2001:db8::1']}\nbanner: {login: ''}\n",
)
write("contexts/site-gone.yml", "start: {gateway: 192.0.2.79}\n")
write("contexts/role-access.yml", "ntp: {servers: [192.0.2.72]}\nsnmp: {contact: access-team}\n")
write("contexts/role-desk.yml", "ntp: {servers: [192.0.2.73]}\n")
write("contexts/role-aisle.yml", "ntp: {servers: [192.0.2.74]}\nlogging: {hosts: []}\n")
write(
    "contexts/model-cisco-c9300-48p.yml",
    "ntp: {servers: [192.0.2.75]}\nlogging: {hosts: [192.0.2.76]}\n",
)
expect("the files fit together", contexts.check(ROOT), [])

source = DataSource.objects.create(name="Standards", type="local", source_url=str(ROOT))
source.sync()
expect("an empty NetBox lacks sites, roles and models", len(settle()), 7)
template = ConfigTemplate.objects.get(name=standards.TEMPLATE[0])
for platform in (ios := Platform.objects.get(slug="ios"), eos := Platform.objects.get(slug="eos")):
    context = ConfigContext.objects.get(name=f"Standard - platform {platform}")
    expect(
        f"and has the standard for {platform} before the first switch",
        (platform.config_template, platform.platform_setting.driver, list(context.platforms.all())),
        (template, standards.DRIVERS[platform.slug], [platform]),
    )
platforms = [ios, eos, Platform.objects.create(name="A child", slug="a-child", parent=ios)]
platforms += [Platform.objects.create(name="Grandchild", slug="z-grandchild", parent=platforms[-1])]
platforms += [Platform.objects.create(name="Firewall", slug="panos")]
sites = [Site.objects.create(name=slug.title(), slug=slug) for slug in ("harbor", "pier", "quay")]
gone = Site.objects.create(name="Gone", slug="gone")
access = DeviceRole.objects.create(name="Access", slug="access")
roles = [access, DeviceRole.objects.create(name="Core", slug="core")]
roles += [
    DeviceRole.objects.create(name=slug, slug=slug, parent=access)
    for slug in ("aisle", "desk", "plain")
]
maker = Manufacturer.objects.create(name="Cisco", slug="cisco")
types = [
    DeviceType.objects.create(manufacturer=maker, model=model, slug=f"cisco-{model.lower()}")
    for model in ("C9300-48P", "C9300-24T")
]
switches = [
    Device.objects.create(
        name=f"sw-{number}", platform=platform, site=site, role=role, device_type=device_type
    )
    for number, (platform, site, role, device_type) in enumerate(
        product(platforms, sites, roles, types)
    )
]

expect("the plan leaves nothing to do and nothing to say", settle(), [])
expect(f"{len(switches)} kinds of switches have the values of the files", compared(), {})
profile = ConfigContextProfile.objects.get()
expect("NetBox has the schema", profile.schema, contexts.load(ROOT / contexts.SCHEMA)[0])
expect(
    "and every context of the standard uses it",
    ConfigContext.objects.exclude(profile=profile).count(),
    0,
)
for number, data in enumerate(
    ({"ntp": {"server": []}}, {"ntp": {"servers": ["192.0.2.300"]}}, {"dns": None})
):
    body = {"name": f"typed {number}", "profile": profile.pk, "data": data}
    expect(f"NetBox refuses {data}", ask("POST", "extras/config-contexts/", body).status_code, 400)

# The same table as in tests/test_contexts.py, for two contexts of the same weight: the later name is the heavier one.
for number, (what, lighter, heavier, wanted) in enumerate(MERGES):
    tag = Tag.objects.create(name=f"case {number}", slug=f"case-{number}")
    for name, data in ((f"case {number} b", heavier), (f"case {number} a", lighter)):
        ConfigContext.objects.create(name=name, weight=500, data={"try": data}).tags.add(tag)
    switches[number].tags.add(tag)
    live = Device.objects.get(pk=switches[number].pk).get_config_context()
    expect(f"merged by NetBox: {what}", live["try"], wanted)
    layers = [({"try": data}, lambda path: "") for data in (lighter, heavier)]
    expect(f"merged from files: {what}", contexts.combine(layers)[0]["try"], wanted)
expect("other people's names are nobody's business", compared(), {})
expect("nor the plan's", settle(), [])

# Somebody else's values under the names of the standard, on every way there is into a switch's values.
tag = Tag.objects.create(name="special", slug="special")
theirs = ConfigContext.objects.create(
    name="Theirs", weight=9000, data={"ntp": {"servers": ["192.0.2.66"]}}
)
theirs.tags.add(tag)
expect("a context for a tag nobody has counts for nobody", compared(), {})
switches[0].tags.add(tag)
change(switches[1], local_context_data={"aaa": {}})
change(switches[2], local_context_data={"rack": 7})
found = compared()
expect("both are found", sorted(found), ["sw-0", "sw-1"])
expect("a context", found["sw-0"][0].split(", and ")[0], "ntp.servers: NetBox has [192.0.2.66]")
expect("and a switch's own data", found["sw-1"][0].split(", and ")[0], "aaa: NetBox has {}")
template = ConfigTemplate.objects.create(name="Theirs", template_code="x")
change(switches[3], config_template=template)
DeviceRole.objects.filter(slug="core").update(config_template=template)
Platform.objects.filter(slug="eos").update(config_template=template)
expect(
    "the plan names them all and leaves them alone",
    settle(),
    [
        "the platform eos has a config template of its own in NetBox, Theirs, instead of the standard",
        "the config context Theirs (weight 9000) is not from standards/ and sets ntp",
        "sw-1 has config context data of its own in NetBox, which counts more than standards/ and sets aaa",
        "sw-3 has a config template of its own in NetBox, Theirs, instead of the standard",
        "the role Core has a config template of its own in NetBox, Theirs, instead of the standard",
    ],
)
theirs.delete()
for switch in switches[1:4]:
    change(switch, local_context_data=None, config_template=None)
DeviceRole.objects.update(config_template=None)
Platform.objects.filter(slug="eos").update(config_template=None)
expect("then all is well again", (compared(), settle()), ({}, []))

# Changed on a page of NetBox.
context = ConfigContext.objects.get(name="Standard - site harbor")
typed = {"data": {"ntp": {"servers": ["203.0.113.9"]}}, "data_file": None, "weight": 9999, "sites": []}
api("PATCH", f"extras/config-contexts/{context.pk}/", typed)
expect("a changed context changes every switch", len(compared()), len(switches))
expect("and gets the reviewed values and the site again", (settle(), compared()), ([], {}))
api("PATCH", f"extras/config-contexts/{context.pk}/", {"is_active": False})
expect("also when it was switched off", (len(compared()) > 0, settle(), compared()), (True, [], {}))
# With its file NetBox takes no other values on its pages; a script can still write them.
ConfigContext.objects.filter(pk=context.pk).update(data={"ntp": {"servers": ["203.0.113.9"]}})
expect("also when only the values were changed", (settle(), compared()), ([], {}))
gone.delete()
keep(force=True)  # NetBox does not notice this one, until it works out the values for another reason
expect("without its site a context counts for every switch", len(compared()), len(switches))
expect(
    "so it is switched off",
    settle(),
    ["Standard - site gone: not in NetBox, so standards/contexts/site-gone.yml counts for no switch"],
)
expect("and no switch has its values", compared(), {})
ConfigContext.objects.filter(name="Standard - site gone").update(is_active=True)
keep(force=True)
expect(
    "nor does a merge leave it like that",
    (len(compared()), source.sync(), compared()),
    (len(switches), None, {}),
)
file = ROOT / "standards/contexts/site-gone.yml"
text = file.read_text(encoding="utf-8")
file.unlink()
source.sync()
file.write_text(text, encoding="utf-8")
source.sync()
expect("or bring it back with its file", compared(), {})

# What a merge brings: the contexts follow by themselves, without a plan.
file = ROOT / "standards/contexts/site-harbor.yml"
text = file.read_text(encoding="utf-8")
file.unlink()
source.sync()
context.refresh_from_db()
expect("a context without its file no longer counts", (context.is_active, compared()), (False, {}))
expect("the plan has nothing to add", len(settle()), 1)
file.write_text(text.replace("71", "81"), encoding="utf-8")
source.sync()
context.refresh_from_db()
expect("it counts again when the file is back", (context.is_active, compared()), (True, {}))
pier = ConfigContext.objects.get(name="Standard - site pier")
good = (ROOT / "standards/contexts/site-pier.yml").read_text(encoding="utf-8")
for bad in ("ntp: {server: [192.0.2.9]}\n", "ntp: [\n", "", "- ntp\n", "{}\n"):
    write("contexts/site-pier.yml", bad)
    write("contexts/role-desk.yml", f"ntp: {{servers: [192.0.2.{100 + len(bad)}]}}\n")
    ended, said, state = sync()
    before, after = pier.data, ConfigContext.objects.get(pk=pier.pk).data
    expect(f"{bad!r} is not taken", after, before)
    expect("NetBox shows that", (ended, state), ("errored", "failed"))
    expect("and which file", "standards/contexts/site-pier.yml is not taken: " in said, True)
    desk = ConfigContext.objects.get(name="Standard - role desk").data
    expect("and holds up no other file", desk["ntp"]["servers"], [f"192.0.2.{100 + len(bad)}"])
write("contexts/site-pier.yml", good)
expect("with the file repaired all is well", sync()[::2], ("completed", "completed"))
schema = (ROOT / contexts.SCHEMA).read_text(encoding="utf-8")
old = "    properties:\n      servers: {$ref: '#/$defs/hosts'}\n"
expect("the schema has the place this check changes", schema.count(old), 1)
write("schema.yml", schema.replace(old, old + "      zone: {type: string, description: a time zone}\n"))
write("contexts/role-desk.yml", "ntp: {servers: [192.0.2.73], zone: CET}\n")
source.sync()
expect("a value that is new in the schema comes with it", compared(), {})
expect(
    "and is there", ConfigContext.objects.get(name="Standard - role desk").data["ntp"]["zone"], "CET"
)
expect("nothing is left for the plan", len(settle()), 1)


# The comparison: a value that is there but empty must not cost the other switches their result.
def addressed(device):
    """Only a switch with an address is compared."""
    port = Interface.objects.create(device=device, name="Vlan1", type="virtual")
    address = f"192.0.2.{IPAddress.objects.count() + 1}/24"
    change(device, primary_ip4=IPAddress.objects.create(address=address, assigned_object=port))


def seen(name, text, whole=None):
    """What Oxidized publishes of a switch: the lines of the standard and the whole configuration."""
    (ROOT / f"observed/standard/{name}.cfg").write_text(text, encoding="utf-8")
    if whole is not None:
        (ROOT / f"observed/configs/{name}.cfg").write_text(whole, encoding="utf-8")


three = switches[:3]
for name in ("standard", "configs"):
    (ROOT / "observed" / name).mkdir(parents=True)
for switch in three:
    addressed(switch)
    seen(switch.name, "ntp server 192.0.2.250\n")
change(three[1], local_context_data={"ntp": {"servers": None}})
ScriptModule.objects.get_or_create(file_root="scripts", file_path=compliance.SCRIPT[0])
script, asked = Script.objects.get(name=compliance.SCRIPT[1]), []
observed = DataSource.objects.create(
    name="Observed state", type="local", source_url=str(ROOT / "observed"), status="syncing"
)
with patch("extras.jobs.ScriptJob.enqueue", side_effect=lambda **what: asked.append(what)):
    compliance.refresh()
    expect("while NetBox reads the configurations nothing is compared", asked, [])
    DataSource.objects.filter(pk=observed.pk).update(status="queued")
    DataSource.objects.get(pk=observed.pk).sync()
expect("and right after that it is", len(asked), 1)
expect("without waiting for a form somebody started", asked[0]["queue_name"], "default")
script.python_class().run(asked[0]["data"], commit=True)
found = dict(ConfigCompliance.objects.values_list("device__name", "status"))
expect("the others have a result", found, {"sw-0": "diff", "sw-1": "errored", "sw-2": "diff"})
failed = ConfigCompliance.objects.get(device=three[1])
expect("and that one says where it failed", "standards/configlets/ios/ntp.j2" in failed.error, True)
change(three[1], local_context_data=None)
script.python_class().run(asked[0]["data"], commit=True)
failed.refresh_from_db()
expect("until it is repaired", (failed.status, failed.error), ("diff", ""))
expect("a fix-up is only a hint", failed.patch.startswith(compliance.ONLY_A_HINT), True)


# Switches that have all of it and write it in their own way.
def own_way(switch):
    """What NetBox renders, with the name in capitals, ports and servers the other way round and, as on IOS XE, all name servers
    on one line."""
    device = Device.objects.get(pk=switch.pk)
    values = device.get_config_context() | {"device": device}
    lines = []
    for word, run in groupby(
        sections.blocks(device.get_config_template().render(context=values)),
        lambda block: block[0].split()[0],
    ):
        run = list(run)
        if word in ("interface", "ntp", "logging"):
            run.reverse()
        lines += [line for block in run for line in block]
    text = "\n".join(lines).replace(f"hostname {device.name}", f"hostname {device.name.upper()}")
    names = re.findall(r"(?m)^ip name-server (\d\S*)$", text)
    together = f"ip name-server {' '.join(reversed(names))}\n"
    return re.sub(r"(?m)(?:^ip name-server \d\S*\n)+", together, text)


def judged():
    """{switch: its result} after NetBox read the configurations and the standard again."""
    with patch("extras.jobs.ScriptJob.enqueue", side_effect=lambda **what: asked.append(what)):
        DataSource.objects.get(pk=observed.pk).sync()
    script.python_class().run(asked[-1]["data"], commit=True)
    return {row.device.name: row for row in ConfigCompliance.objects.all()}


arista = next(switch for switch in switches if switch.platform == eos and switch.site == sites[0])
addressed(arista)
transparent = "vtp mode transparent\n"
texts = {switch.name: own_way(switch) for switch in (three[0], three[2], arista)}
typed = "\nvlan 77\n name lab\ninterface GigabitEthernet1/0/1\n description by hand\n"
seen("sw-0", texts["sw-0"], transparent + typed)
seen("sw-1", "", transparent)
seen("sw-2", texts["sw-2"], "vtp mode server\n")
seen(arista.name, texts[arista.name], "")
found = judged()
expect(
    "a switch that meets the standard does so however it writes it",
    {name: row.diff for name, row in found.items() if name != "sw-1"},
    dict.fromkeys(("sw-0", "sw-2", arista.name), ""),
)
expect("NetBox says so", found["sw-0"].status, "compliant")
expect("ports and VLANs are not looked at", "vlan 77" in found["sw-0"].actual_config, False)
expect(
    "a switch without one line of it has no error, it only lacks everything",
    (found["sw-1"].status, found["sw-1"].error, "ntp server" in found["sw-1"].missing),
    ("diff", "", True),
)
seen("sw-0", texts["sw-0"].replace("hostname SW-0", "hostname SW-00"), transparent)
found = judged()
expect("another name shows", "-hostname SW-00" in found["sw-0"].diff, True)

# A platform nobody compared so far, as the form New template makes it.
running = "hostname spine-1\nntp server 192.0.2.10 use-vrf management\n"
for name, starts, absent in (("ntp", "ntp server", False), ("no_telnet", "feature telnet", True)):
    for path, text in draft(ROOT, "nxos", name, starts, running, absent).items():
        (ROOT / path).parent.mkdir(exist_ok=True)
        (ROOT / path).write_text(text, encoding="utf-8")
expect("its files fit", contexts.check(ROOT), [])
DataSource.objects.get(pk=source.pk).sync()
expect("the plan attaches it", (len(settle()), standards.plan(standards.load(ROOT), api)[0]), (1, []))
nexus = Platform.objects.get(slug="nxos")
expect("with its driver", nexus.platform_setting.driver, "cisco_nxos")
spines = [
    Device.objects.create(
        name=f"spine-{number}", platform=nexus, site=sites[0], role=roles[1], device_type=types[0]
    )
    for number in (1, 2, 3)
]
for switch in spines:
    addressed(switch)
line = "ntp server 192.0.2.10 use-vrf management\n"
seen("spine-1", line, running)
seen("spine-2", line + "feature telnet\n", running + "feature telnet\n")
seen("spine-3", "", "hostname spine-3\n")
found = judged()
expect(
    "and its switches are compared",
    {name: found[name].status for name in ("spine-1", "spine-2", "spine-3")},
    {"spine-1": "compliant", "spine-2": "diff", "spine-3": "diff"},
)
expect("what is too much shows", found["spine-2"].extra, "feature telnet")
expect("what is missing too", found["spine-3"].missing, line.strip())

# The setup leaves everything but the standard out of the data source, and removes what was in it before that rule.
(ROOT / "other").mkdir()
for name in ("unused.txt", "used.j2"):
    (ROOT / "other" / name).write_text("text", encoding="utf-8")
source.refresh_from_db()
source.sync()
used = DataFile.objects.get(path="other/used.j2")
ConfigTemplate.objects.create(name="own", template_code="text", data_source=source, data_file=used)
source.ignore_rules = review_setup.IGNORE["Standards"]
source.save()
source.sync()
paths = DataFile.objects.filter(source=source).values_list("path", flat=True)
before = {*paths}
expect("NetBox itself keeps them", {"other/unused.txt", "other/used.j2"} <= before, True)
script = Path(os.environ["REPO"], "automation/review-setup.sh").read_text(encoding="utf-8")
exec(re.search(r"manage.py shell -c '(.*?)'", script, re.DOTALL)[1], {})
wanted = {path for path in before if path.startswith("standards/")} | {"other/used.j2"}
expect("the setup leaves the standard and what somebody uses", {*paths.all()}, wanted)
folder.cleanup()
print("CONTEXTS PASSED")
