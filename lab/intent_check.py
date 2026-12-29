"""Push safety inside a throwaway NetBox: `manage.py shell < lab/intent_check.py`. Never on a database in use.

What only a real NetBox can show: which edits are refused outside a branch, that a merged baseline tag brings the buttons,
that the preview knows a switch's documented uplinks, who may merge what, what the forms Plan push and Push ask Semaphore
for, and that the rights in gitops/netbox/access.yml are enough and no more. The rules themselves: tests/test_intent.py,
tests/test_approval.py.
"""

import json
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from core.models import DataFile, DataSource, Job
from dcim.forms import CableForm, InterfaceForm
from dcim.models import Cable, Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.test.utils import setup_test_environment
from extras.models import ConfigContext, ConfigTemplate, ScriptModule, Tag, TaggedItem
from ipam.forms import VLANForm
from ipam.models import VLAN, IPAddress, Role
from netbox_branching.forms import BranchForm
from netbox_branching.jobs import MergeBranchJob
from netbox_branching.models import Branch
from netops_netbox import approval, device_list, follow, home, preview, sections, semaphore
from netops_netbox.models import SwitchPorts
from netops_netbox.template_content import DeviceButtons
from utilities.exceptions import AbortRequest

from lab.netbox_api import Api, groups
from lab.netbox_api import client as journal_client
from netops import actions

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")

SOURCE = settings.PLUGINS_CONFIG["netops_netbox"]["observed_source"]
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
RUNNING = "hostname access-1\narchive\n path flash:a\ninterface GigabitEthernet1\n description core\ninterface GigabitEthernet2\n description desk\n"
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
    config_template=ConfigTemplate.objects.create(name=sections.TEMPLATE, template_code=TEMPLATE),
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

VLAN.objects.bulk_create([VLAN(site=site, vid=vid, name=f"v{vid}") for vid in (10, 20)])
users, cameras = VLAN.objects.order_by("vid")
Interface.objects.filter(pk=desk.pk).update(mode="tagged")  # without a mode NetBox drops its VLANs
for field, value in (
    ("name", "GigabitEthernet9"),
    ("mgmt_only", True),
    ("enabled", False),
    ("description", "x"),
    ("mode", "access"),
    ("untagged_vlan", users),
):
    port = Interface.objects.get(pk=desk.pk)
    port.snapshot()
    setattr(port, field, value)
    expect(f"{field} of a port is refused outside a branch", refused(port.save), True)
port = Interface.objects.get(pk=desk.pk)
port.snapshot()
port.label = "outlet 12"
expect("other fields are free", refused(port.save), False)
through = Interface.tagged_vlans.through
through.objects.bulk_create([through(interface=desk, vlan=users)])
for what, change in (
    ("another tagged VLAN", lambda: desk.tagged_vlans.add(cameras)),
    ("one less", lambda: desk.tagged_vlans.remove(users)),
    ("other tagged VLANs", lambda: desk.tagged_vlans.set([cameras])),
    ("no tagged VLAN", lambda: desk.tagged_vlans.clear()),
    ("a new VLAN", VLAN(site=site, vid=30, name="v30").save),
    ("a VLAN without its site", lambda: VLAN(vid=30, name="v30").save()),
    ("a VLAN that goes", VLAN.objects.get(vid=20).delete),
    ("all of them", lambda: VLAN.objects.filter(site=site).delete()),
    (
        "a new port that says something",
        Interface(device=desk.device, name="GigabitEthernet3", type="other", mode="access").save,
    ),
):
    expect(f"{what} is refused outside a branch", refused(change), True)
users.snapshot()
users.name = "people"
expect("another name of a VLAN is refused outside a branch", refused(users.save), True)
expect(
    "all of it is as before",
    (
        list(VLAN.objects.order_by("vid").values_list("vid", "name")),
        [vlan.vid for vlan in desk.tagged_vlans.all()],
        desk.device.interfaces.count(),
    ),
    ([(10, "v10"), (20, "v20")], [10], 2),
)
# A router its cloud manages: nothing here is pushed to it, so its ports are free.
router = Device.objects.create(
    name="ion-1",
    site=site,
    role=role,
    device_type=kind,
    platform=Platform.objects.create(name="ion", slug="ion"),
)
wan = Interface.objects.create(device=router, name="1", type="other", mode="tagged")
expect("a cloud router's tagged VLANs are free", refused(lambda: wan.tagged_vlans.add(users)), False)
expect("also to take away", refused(wan.tagged_vlans.clear), False)
router.delete()
through.objects.all().delete()
Interface.objects.filter(pk=desk.pk).update(mode="")

# What a push goes by keeps its name, for the setup's `admin` as well.
phones, spare = (Role.objects.create(name=name, slug=name.lower()) for name in ("Voice", "Spare"))
VLAN.objects.filter(vid=20).update(role=phones)
marks = [Tag.objects.create(name=slug, slug=slug) for slug in (sections.FOUND, "critical")]
on_vlan = TaggedItem.objects.bulk_create(
    [TaggedItem(content_type=ContentType.objects.get_for_model(VLAN), object_id=users.pk, tag=marks[0])]
)


def renamed(item, slug):
    item = type(item).objects.get(pk=item.pk)
    item.slug = slug
    return item.save


for item, slug, wanted in (
    (phones, "phones", True),
    (spare, "phones", False),
    (marks[0], "found", True),
    (marks[1], sections.MANAGED, True),
    (marks[1], "important", False),
):
    expect(f"{item} becomes {slug}", refused(renamed(item, slug)), wanted)
expect("the tag of a VLAN from one switch stays", refused(marks[0].delete), True)
TaggedItem.objects.filter(pk__in=[item.pk for item in on_vlan]).delete()
expect("unless no VLAN has it", refused(marks[0].delete), False)
VLAN.objects.filter(vid=20).update(role=None)
expect(
    "a new port without values is free",
    refused(Interface(device=core, name="Gi9", type="other").save),
    False,
)
expect(
    "on a switch NetBox does not push to it may go",
    refused(core.interfaces.get(name="Gi9").delete),
    False,
)

expect("documented uplinks", device_list.uplinks([access.pk]), {access.pk: {"GigabitEthernet1"}})
air = Device.objects.create(
    name="air-1", site=site, device_type=kind, role=DeviceRole.objects.create(name="AP", slug="ap")
)
cable = Cable(
    a_terminations=[desk],
    b_terminations=[Interface.objects.create(device=air, name="Gi0", type="other")],
)
cable.save()
expect(
    "the cable to an access point",
    device_list.uplinks([access.pk], to_ap=True),
    {access.pk: {"GigabitEthernet2"}},
)
cable.delete()
air.delete()

Interface.objects.filter(pk=desk.pk).update(description="desk")
Interface.objects.filter(pk=up.pk).update(description="core")
source = DataSource.objects.create(name=SOURCE, type="local", source_url="/nowhere")
DataFile.objects.create(
    source=source,
    path="configs/access-1.cfg",
    data=RUNNING.encode(),
    size=len(RUNNING),
    hash="0" * 64,
    last_updated="2026-01-01T00:00Z",
)
access.refresh_from_db()
found = preview.preview(access, SOURCE)
expect("a switch nobody looked at yet gets nothing", found.get("send"), "")
same, _ = preview.rendered(access)
SwitchPorts.objects.create(
    device=access,
    seen={},
    digest="looked at",
    agreed=sections.settle("eos", STANDARD, RUNNING, same, ""),
)
# As the merge of a branch would leave them.
Interface.objects.filter(pk=desk.pk).update(description="desk 12")
access = Device.objects.get(pk=access.pk)
found = preview.preview(access, SOURCE)
expect(
    "the preview shows the lines",
    found.get("send"),
    "interface GigabitEthernet2\n   description desk 12\n",
)
Interface.objects.filter(pk=up.pk).update(enabled=False)
access = Device.objects.get(pk=access.pk)
found = preview.preview(access, SOURCE)
expect(
    "the preview refuses to close the uplink",
    "GigabitEthernet1 may be the way" in found.get("error", ""),
    True,
)

admin = get_user_model().objects.create_superuser("check", "check@example.org", "x")
journal_client.force_authenticate(
    get_user_model().objects.create_superuser("netops-journal", password=None)
)
with (
    patch.object(actions, "NetBox", Api),
    patch.object(actions.netdisco, "seen_after", return_value=True),
):
    journal = actions.Journal(
        type("Target", (), {"name": access.name, "address": "192.0.2.10"}), desk.name
    )
    journal.write("bounce, automatic, by flows")
    expect("journal counts automatic attempts", journal.count("bounce", **journal.on), 1)
    expect("unfinished restart", journal.unconfirmed(), True)
    journal.write("bounce worked, by flows", "success")
    expect("confirmed restart", journal.unconfirmed(), False)
    journal_client.force_authenticate(admin)
    journal.write("bounce worked, by flows", "success")
    expect("a different journal writer cannot confirm it", journal.unconfirmed(), True)


def buttons(device):
    html = str(
        DeviceButtons({"object": device, "request": type("Request", (), {"user": admin})()}).buttons()
    )
    return [label for label in ("Baseline", "Branch preview", "Plan push") if label in html]


expect("only the baseline before there is one", buttons(access), ["Baseline"])
tag = Tag.objects.create(name=sections.MANAGED, slug=sections.MANAGED)
expect("a tag on main cannot grant a baseline", refused(lambda: access.tags.add(tag)), True)
# Fixture for a previously merged baseline. The next baseline is exercised through the branch API below.

TaggedItem.objects.bulk_create(
    [TaggedItem(content_type=ContentType.objects.get_for_model(Device), object_id=access.pk, tag=tag)]
)
expect("buttons after it", buttons(access), ["Branch preview", "Plan push"])

# NetBox pushes to it now: what decides its lines changes only in a branch, too.
access = Device.objects.get(pk=access.pk)
for field, value in (
    ("site", Site.objects.create(name="Depot", slug="depot")),
    ("platform", Platform.objects.create(name="EOS", slug="eos")),
):
    access.snapshot()
    before = getattr(access, field)
    setattr(access, field, value)
    expect(f"another {field} is refused outside a branch", refused(access.save), True)
    setattr(access, field, before)
access.snapshot()
access.comments = "in the cellar"
expect("other fields of the switch are free", refused(access.save), False)
expect("a port of it stays", refused(Interface.objects.get(pk=desk.pk).delete), True)
expect("also with others", refused(lambda: Interface.objects.filter(device=access).delete()), True)
port = Interface.objects.create(device=access, name="Loopback0", type="virtual")
expect("one a push never touches may go", refused(port.delete), False)
expect("all ports are there", access.interfaces.count(), 2)

# The pages, as a person opens them.
Interface.objects.filter(pk=up.pk).update(enabled=True)
client = Client(HTTP_HOST="netbox")
client.force_login(admin)
page = client.get(f"/dcim/devices/{access.pk}/planned-config/")
html = page.content.decode()
expect("the planned configuration opens", page.status_code, 200)
expect("a jump to the first change", ('href="#change"' in html, html.count('id="change"')), (True, 1))
expect(
    "the old line is red",
    'bg-red-lt" id="change" style="scroll-margin-top: 12rem">-  description desk</span>' in html,
    True,
)
expect("the new line is green", 'bg-green-lt">+  description desk 12</span>' in html, True)
expect("other lines are there without a colour", 'px-3">  hostname access-1</span>' in html, True)
with patch.object(sections, "_to_know", return_value=["VLAN 9 goes from this switch"]):
    html = client.get(f"/dcim/devices/{access.pk}/planned-config/").content.decode()
expect("what the lines do not say", "<div>VLAN 9 goes from this switch</div>" in html, True)
only = client.get(f"/dcim/devices/{access.pk}/planned-config/?changes").content.decode()
expect(
    "only the changes",
    ("hostname access-1</span>" in only, "GigabitEthernet2</span>" in only),
    (False, True),
)
expect(
    "a tab on the switch",
    "planned-config/" in client.get(access.get_absolute_url()).content.decode(),
    True,
)
page = client.get("/plugins/netops/branch-changes/")
expect(
    "without a branch it says so",
    (page.status_code, "No branch is active" in page.content.decode()),
    (200, True),
)
reader = get_user_model().objects.create_user("reader", "reader@example.org", "x")
client.force_login(reader)
expect(
    "nobody else sees configurations",
    client.get(f"/dcim/devices/{access.pk}/planned-config/").status_code,
    403,
)
expect("nor the branch's", client.get("/plugins/netops/branch-changes/").status_code, 403)

# Who may approve: a real branch, changed by one person through the API, merged by others.
folder = Path(tempfile.mkdtemp())
settings_file, approval.ACCESS = folder / "onboarding.yml", folder / "access.yml"
device_list.SETTINGS = settings_file
settings_file.write_text("management_networks: [192.0.2.0/24]\n")
approval.ACCESS.write_text(
    "people:\n  jane: {operator: jane, privileged: jane-adm}\n  ann: {operator: ann, privileged: ann-adm}\n"
)
people = {
    name: get_user_model().objects.create_superuser(name, f"{name}@example.org", "x")
    for name in ("jane", "jane-adm", "ann-adm")
} | {"check": admin}
branch = Branch(name="approval", owner=people["jane"])
branch.save(provision=False)
branch.provision(user=people["jane"])
branch.refresh_from_db()
client.force_login(people["jane"])
answer = client.patch(
    f"/api/dcim/interfaces/{desk.pk}/",
    {"description": "approved"},
    content_type="application/json",
    headers={"X-NetBox-Branch": branch.schema_id},
)
expect("jane changes a port in a branch", answer.status_code, 200)
answer = client.patch(
    f"/api/dcim/devices/{core.pk}/",
    {"tags": [tag.pk]},
    content_type="application/json",
    headers={"X-NetBox-Branch": branch.schema_id},
)
expect("the baseline can be proposed", answer.status_code, 200)
expect("proposed baseline does not grant a push", buttons(core), ["Baseline"])


def merge(name):
    fresh = Branch.objects.get(pk=branch.pk)
    try:
        fresh.merge(user=people[name])
    except PermissionError as why:
        return str(why)
    return Interface.objects.get(pk=desk.pk).description


expect("she may not approve it", "is no privileged account" in merge("jane"), True)
expect("not with her other account either", "somebody else has to merge it" in merge("jane-adm"), True)
client.force_login(people["jane-adm"])
said = client.get(f"/plugins/branching/branches/{branch.pk}/merge/", follow=True).content.decode()
expect("the merge page says so", "somebody else has to merge it" in said, True)
expect("the branch is still there to be approved", Branch.objects.get(pk=branch.pk).status, "ready")
expect("nor may the shared account", "is no privileged account" in merge("check"), True)


# What ann approves is what she saw.
def work(value):
    client.force_login(people["jane"])
    path = f"/api/dcim/interfaces/{desk.pk}/"
    head = {"X-NetBox-Branch": branch.schema_id}
    body = {"description": value}
    client.patch(path, body, content_type="application/json", headers=head)


merge_page = f"/plugins/branching/branches/{branch.pk}/merge/"
client.force_login(people["ann-adm"])
expect("ann opens the merge page", client.get(merge_page).status_code, 200)
work("slipped in")
client.force_login(people["ann-adm"])
client.post(merge_page, {"commit": "on", "merge_strategy": "iterative"})
job = Job.objects.filter(name=MergeBranchJob.name).latest("created")
MergeBranchJob.handle(job, commit=False)  # as the page asked for it: its box was closed
job.refresh_from_db()
expect(
    "what jane does after that is not approved",
    (
        job.status,
        "after you opened its merge page" in job.error,
        Branch.objects.get(pk=branch.pk).status,
    ),
    ("errored", True, "ready"),
)
expect("whoever starts the merge", "after you opened its merge page" in merge("ann-adm"), True)
client.get(merge_page)
work("approved")
client.force_login(people["ann-adm"])
client.get(f"/plugins/branching/branches/{branch.pk}/")
expect("another page is no look at it", "after you opened its merge page" in merge("ann-adm"), True)
client.get(merge_page)
look = follow.run
with patch.object(follow, "run", side_effect=lambda ids: (work("slipped in late"), look(ids))):
    late = merge("ann-adm")
expect("nor what she adds while the merge looks at the switches", "after you opened" in late, True)
# Through the API there is no page: then it counts when she asked.
approval.cache.clear()
job = MergeBranchJob.enqueue(instance=branch, user=people["ann-adm"])
work("slipped in again")
MergeBranchJob.handle(job)
job.refresh_from_db()
expect("nor what comes after an API call", "after you opened its merge page" in job.error, True)
work("approved")
client.force_login(people["ann-adm"])
client.get(merge_page)
expect("ann approves", merge("ann-adm"), "approved")
found = {
    item.name: client.get(f"/api/plugins/netops/agreed/{item.pk}/").json()["approved"]
    for item in (access, core)
}
expect(
    "the push job learns who approved which port",
    {name: {on: (it["name"], it["by"]) for on, it in lines.items()} for name, lines in found.items()},
    {"access-1": {"interface GigabitEthernet2": ("approval", "ann-adm")}, "core-1": {}},
)

# Plan push and Push: which questions reach Semaphore, and what comes back. Semaphore itself is lab/push_live.py.
module = ScriptModule.objects.get(file_path="netops.py")
forms = module.module_scripts
row = {script.name: script.pk for script in module.scripts.all()}
ConfigContext.objects.create(name="ios", data={"standard": {"offer": ["ntp", "snmp"]}})
expect("only a merged baseline enables the buttons", buttons(core), ["Branch preview", "Plan push"])
asked, answer = [], {}


def run(project, template, answers, message, timeout=900):
    asked.append((project, template, answers))
    lines = ["TASK [Publish the plan and the digest the push must supply] ***"]
    lines += ("ok: [localhost] => " + json.dumps({"msg": answer}, indent=4)).splitlines()
    return {"status": "success", "output": [*lines, "PLAY RECAP"], "url": "https://x", "task": 1}


ask, semaphore.run = semaphore.run, run


def press(name, query):
    """Open the form with what the link says, submit it as shown, and run it: (its log, its output)."""
    page = client.get(f"/extras/scripts/{row[name]}/?{query}")
    expect(f"{name} opens", page.status_code, 200)
    shown, script = page.context["form"], forms[name]()
    values = {key: shown[key].value() for key in shown.fields if shown[key].value()}
    for pk in (
        values.get("device", []) if isinstance(values.get("device"), list) else [values.get("device")]
    ):
        chosen = re.search(rf'<option value="{pk}"[^>]*selected', page.content.decode())
        expect("the switch is chosen in the form", bool(chosen) or not pk, True)
    # A browser sends a list for a field that takes several.
    several = ("device", "blocks") if name == "PlanPush" else ()
    values |= {key: [values[key]] for key in several if isinstance(values.get(key), str)}
    form = script.as_form(values)
    if not form.is_valid():
        raise SystemExit(f"FAIL {name}: {form.errors.as_text()}")
    data = {key: value for key, value in form.cleaned_data.items() if not key.startswith("_")}
    output = script.run(data, True)
    return "\n".join(entry["message"] for entry in script.messages), output


setup_test_environment()  # pages say which form they show
client.force_login(admin)
window = {"ticket": "CHG-7", "owner": "team", "start": "2026-01-01", "end": "2026-01-02"}
lines = {"converged": False, "send": ["ntp server 192.0.2.1"], "rollback": ["no ntp server 192.0.2.1"]}
closed, lines = lines, lines | {"window": window}
answer.update(
    switches={"core-1": lines, "access-1": lines | {"converged": True}}, refused={}, sha256="a" * 64
)
log, output = press(
    "PlanPush",
    f"device={access.pk}&device={core.pk}&blocks=ntp&blocks=snmp&first={core.pk}&passwords=on",
)
wanted = {"switches": "core-1,access-1", "blocks": "ntp,snmp", "passwords": "again"}
expect("both switches, the chosen one first", asked.pop(), ("NetOps", "intent plan", wanted))
expect(
    "the lines of the one that differs",
    output.splitlines()[:2],
    ["! core-1: send", "ntp server 192.0.2.1"],
)
link = re.search(r"\(/extras/scripts/\d+/\?(.*?)\) \(privileged", log)[1]
log, _ = press("Push", link)
expect(
    "the link pushes what was planned",
    asked.pop(),
    ("NetOps write", "intent", wanted | {"approval": "a" * 64}),
)
answer.clear()
answer.update(switches={}, refused={"access-1": "the switch does not answer"})
log, _ = press("PlanPush", f"device={access.pk}")
expect("one switch, ports and VLANs", asked.pop()[2], {"switches": "access-1"})
expect("no push when one is refused", ("does not answer" in log, "(privileged" in log), (True, False))
merged = client.get(branch.get_absolute_url()).content.decode()
expect("a merged branch has the button", f"/?branch={branch.pk}" in merged, True)
log, _ = press("PlanPush", f"branch={branch.pk}")
expect(
    "the branch covers the port edit and newly managed switch, and only what it changed",
    asked.pop()[2],
    {"switches": "access-1,core-1", "change": str(branch.pk)},
)
answer.update(refused={"core-1": "the switch does not answer"})
press("PlanPush", f"branch={branch.pk}&device={core.pk}")
expect("or one of its switches", asked.pop()[2], {"switches": "core-1", "change": str(branch.pk)})
for query, why in (
    (f"branch={branch.pk}&blocks=ntp", "A branch changes ports and VLANs"),
    (f"device={access.pk}&exact=on", "ports and VLANs are never put back"),
):
    log, _ = press("PlanPush", query)
    expect(f"refused: {why}", (why in log, asked), (True, []))

# What stays on a switch is told with the plan, as typed there, and the link for the push asks for the same.
answer.clear()
answer.update(
    switches={
        "access-1": lines
        | {
            "look at": ["interface x: the switch has description [a](b), NetBox nothing"],
            "know": ["password x: sent again"],
            "approved in NetBox": [{"by": "ann-adm", "name": "a [b](c)", "on": ["vlan 10"]}],
            "countdown": "5 minutes",
        }
    },
    refused={},
    sha256="b" * 64,
)
log, _ = press("PlanPush", f"device={access.pk}&blocks=ntp&exact=on")
expect(
    "exactly like the standard",
    asked.pop()[2],
    {"switches": "access-1", "blocks": "ntp", "exact": "yes"},
)
page = f"/plugins/netops/changed-on-switches/?device={access.pk}"
expect(
    "it stays",
    f"access-1: [stays as it is]({page}): `interface x: the switch has description [a](b), NetBox nothing`"
    in log,
    True,
)
for text in (
    "access-1: `password x: sent again`",
    "access-1: approved by `ann-adm` in branch `a [b](c)`: vlan 10",
    "access-1: the switch undoes it by itself after 5 minutes",
):
    expect(text, text in log, True)
log, _ = press("Push", re.search(r"\(/extras/scripts/\d+/\?(.*?)\) \(privileged", log)[1])
expect(
    "the push is for the same",
    asked.pop()[2],
    {"switches": "access-1", "blocks": "ntp", "exact": "yes", "approval": "b" * 64},
)
expect("and everything was saved", "saved to startup" in log, True)
answer["note"] = "not saved: access-1: somebody else typed [a](b)"
log, _ = press("Push", f"switches=access-1&approval={'b' * 64}")
asked.clear()
expect(
    "what is not saved is named, with what was typed there meanwhile",
    ("Not saved: `access-1: somebody else typed [a](b)`" in log, "saved to startup" in log),
    (True, False),
)
del answer["note"]

answer["switches"] = {"access-1": lines, "core-1": closed}
log, output = press("PlanPush", f"device={access.pk}&device={core.pk}")
asked.clear()
expect(
    "without a change window the plan is shown and there is no way to push it",
    ("no change window for core-1" in log, "(privileged" in log, "! core-1: send" in output),
    (True, False, True),
)

# A changed serial must not inherit an exception. Never turn a missing health feed into an all-clear.
Device.objects.filter(pk=access.pk).update(serial="LAB1004")
notes = folder / "compliance-exceptions.yml"
notes.write_text(
    "- {device: access-1, serial: LAB1004, rule: ntp, owner: team, ticket: CHG-4100, "
    "reason: legacy clock, expires: 2000-01-01}\n"
)
expect("no reports is not healthy", bool(home._reports([])), True)
expect("reports need a result", bool(home._reports([{"name": "Backup", "results": []}])), True)
home.problems = lambda: home._reports([])
page = client.get("/plugins/netops/")
expect("Start opens", page.status_code, 200)
expect("inventory gaps", page.context["coverage"], {"total": 2, "no_ip": 2, "no_serial": 1})
for text in ("Awaiting reports", "Expired", "CHG-4100", "legacy clock"):
    expect(text, text in page.content.decode(), True)
client.force_login(reader)
expect(
    "notes respect device permissions",
    "CHG-4100" in client.get("/plugins/netops/").content.decode(),
    False,
)
client.force_login(admin)
for text in ("- C9300\n", "C9300\n", "C9300: {\n", "C9300: {version: 17.12.4}\n"):
    (folder / "firmware.yml").write_text(text)
    expect(f"Start opens with {text!r}", client.get("/plugins/netops/").status_code, 200)
(folder / "firmware.yml").unlink()
Device.objects.filter(pk=access.pk).update(serial="LAB1005")
expect(
    "replacement inherits no exception",
    "CHG-4100" in client.get("/plugins/netops/").content.decode(),
    False,
)
notes.write_text("- {}\n")
expect(
    "malformed notes are visible",
    "Cannot read compliance exceptions" in client.get("/plugins/netops/").content.decode(),
    True,
)

# With the rights people really have, and nobody a superuser.
given = groups()
for name, group in (("olga", "netops-operators"), ("olga-adm", "netops-privileged")):
    people[name] = get_user_model().objects.create_user(name, f"{name}@example.org", "x")
    people[name].groups.add(given[group])
seen = {
    f"{kind.app_label}.{kind.model}"
    for right in people["olga"].groups.get().object_permissions.filter(actions__contains=["view"])
    for kind in right.object_types.all()
}
hidden = {
    "wireless.wirelesslan",
    "wireless.wirelesslangroup",
}  # they show passwords; such ports are not theirs to edit
for form in (InterfaceForm, VLANForm, CableForm, BranchForm):
    asks = {
        field.queryset.model._meta.label_lower
        for field in form.base_fields.values()
        if getattr(field, "queryset", None) is not None
    }
    expect(f"{form.__name__} loses nothing", asks - seen - hidden, set())
client.force_login(people["olga"])
port = f"/api/dcim/interfaces/{desk.pk}/"
said = client.patch(port, {"description": "on main"}, content_type="application/json")
expect(
    "the API refuses a port on main",
    (said.status_code, "in a branch" in said.json()["detail"]),
    (400, True),
)
said = client.post(
    "/dcim/interfaces/edit/", {"pk": [desk.pk, up.pk], "description": "on main", "_apply": "1"}
)
expect("so does Edit selected", "in a branch" in said.content.decode(), True)
expect("nothing of it is there", Interface.objects.filter(description="on main").count(), 0)
said = client.patch(port, {"wireless_lans": []}, content_type="application/json")
expect("a right for ports without a wireless LAN", said.status_code, 200)
undo = f"/plugins/branching/branches/{branch.pk}/revert/"
expect("an operator undoes no merge", client.post(undo, {"commit": "on"}).status_code, 403)
expect("nor through the API", client.post(f"/api{undo}", {"commit": True}).status_code, 403)
client.force_login(people["olga-adm"])
expect("somebody who approves can", client.get(undo).status_code, 200)
who = get_user_model().objects.get(username="olga-adm")
mine = {script.name for script in module.scripts.all() if who.has_perm("extras.run_script", script)}
expect("and pushes, but prepares nothing", ("Push" in mine, "Baseline" in mine), (True, False))
client.force_login(admin)

# What one switch, or a program that is down, may not do to the others.
ConfigContext.objects.all().delete()
template = ConfigTemplate.objects.get(name=sections.TEMPLATE)
ConfigTemplate.objects.filter(pk=template.pk).update(template_code=TEMPLATE + "{{ 1 // parts }}")
for item, parts in ((access, 1), (core, 0)):
    data = {"standard": STANDARD, "parts": parts}
    Device.objects.filter(pk=item.pk).update(local_context_data=data)
expect(
    "a template that fails",
    "division" in preview.preview(Device.objects.get(pk=core.pk), SOURCE)["error"],
    True,
)
expect("its page opens", client.get(f"/dcim/devices/{core.pk}/planned-config/").status_code, 200)
found = preview.preview(Device.objects.get(pk=access.pk), SOURCE)
expect("the other switch has its lines", (found.get("error"), "send" in found), (None, True))
ConfigTemplate.objects.filter(pk=template.pk).update(template_code=TEMPLATE)
twin = Device.objects.create(
    name="access-1",
    site=Site.objects.get(slug="depot"),
    role=role,
    device_type=kind,
    platform=platform,
    local_context_data={"standard": STANDARD},
)
for status, of_access in (("active", True), ("planned", False)):
    Device.objects.filter(pk=twin.pk).update(status=status)
    for item, wanted in ((access, of_access), (twin, True)):
        found = preview.preview(Device.objects.get(pk=item.pk), SOURCE)
        expect(
            f"a second access-1 is {status}: whose backup it is",
            "another device has this name" in found.get("error", ""),
            wanted,
        )


class Semaphore(BaseHTTPRequestHandler):
    """What it answers to the start of a task, and later."""

    start = later = ()

    def answer(self, body, length=None):
        self.send_response(200)
        self.send_header("Content-Length", str(length or len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/projects":
            self.answer(b'[{"id": 1, "name": "NetOps"}]')
        elif self.path.endswith("/templates"):
            self.answer(b'[{"id": 2, "name": "intent plan"}]')
        else:
            self.answer(*self.later)

    def do_POST(self):
        self.answer(*self.start)

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Semaphore)
threading.Thread(target=server.serve_forever, daemon=True).start()
settings.PLUGINS_CONFIG["netops_netbox"]["semaphore_internal"] = (
    f"http://127.0.0.1:{server.server_port}"
)
begun, page, cut = (b'{"id": 77, "status": "waiting"}',), (b"<html>busy</html>",), (b'{"id":', 99)
with patch.object(semaphore, "PATIENCE", ()), patch.object(semaphore.time, "sleep"):
    for later in (page, cut):
        Semaphore.start, Semaphore.later = begun, later
        found = ask("NetOps", "intent plan", {}, "")
        expect("nobody knows how it went", (found["status"], found["task"]), (semaphore.UNKNOWN, 77))
    for Semaphore.start in (page, cut):
        try:
            why = str(ask("NetOps", "intent plan", {}, ""))
        except semaphore.NoAnswer as error:
            why = str(error)
        expect(
            "nobody knows whether it runs", "The job may run all the same: look at http" in why, True
        )
server.shutdown()
print("INTENT PASSED")
