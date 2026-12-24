"""Push safety inside a throwaway NetBox: `manage.py shell < lab/intent_check.py`. Never on a database in use.

What only a real NetBox can show: which edits are refused outside a branch, that a merged baseline tag brings the buttons,
that the preview knows a switch's documented uplinks, and what the forms Plan push and Push ask Semaphore for. The rules themselves: tests/test_intent.py.
"""

import json
import re
import tempfile
from pathlib import Path

from core.models import DataFile, DataSource
from dcim.models import Cable, Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.test.utils import setup_test_environment
from extras.models import ConfigContext, ConfigTemplate, ScriptModule, Tag
from ipam.models import IPAddress
from netbox_branching.models import Branch
from netops_netbox import approval, device_list, preview, sections, semaphore
from netops_netbox.template_content import DeviceButtons
from utilities.exceptions import AbortRequest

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


def buttons(device):
    html = str(
        DeviceButtons({"object": device, "request": type("Request", (), {"user": admin})()}).buttons()
    )
    return [label for label in ("Branch preview", "Plan push") if label in html]


expect("no buttons before a baseline", buttons(access), [])
access.tags.add(Tag.objects.create(name=sections.MANAGED, slug=sections.MANAGED))
expect("buttons after it", buttons(access), ["Branch preview", "Plan push"])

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
}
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


def merge(name):
    fresh = Branch.objects.get(pk=branch.pk)
    try:
        fresh.merge(user=people[name])
    except PermissionError as why:
        return str(why)
    return Interface.objects.get(pk=desk.pk).description


expect("she may not approve it", "somebody else has to merge it" in merge("jane"), True)
expect("not with her other account either", "somebody else has to merge it" in merge("jane-adm"), True)
client.force_login(people["jane-adm"])
said = client.get(f"/plugins/branching/branches/{branch.pk}/merge/", follow=True).content.decode()
expect("the merge page says so", "somebody else has to merge it" in said, True)
expect("the branch is still there to be approved", Branch.objects.get(pk=branch.pk).status, "ready")
expect("ann approves", merge("ann-adm"), "approved")

# Plan push and Push: which questions reach Semaphore, and what comes back. Semaphore itself is lab/push_live.py.
module = ScriptModule.objects.get(file_path="netops.py")
forms = module.module_scripts
row = {script.name: script.pk for script in module.scripts.all()}
ConfigContext.objects.create(name="ios", data={"standard": {"offer": ["ntp", "snmp"]}})
core.tags.add(Tag.objects.get(slug=sections.MANAGED))
asked, answer = [], {}


def run(project, template, answers, message, timeout=900):
    asked.append((project, template, answers))
    lines = ["TASK [Publish the plan and the digest the push must supply] ***"]
    lines += ("ok: [localhost] => " + json.dumps({"msg": answer}, indent=4)).splitlines()
    return {"status": "success", "output": [*lines, "PLAY RECAP"], "url": "https://x", "task": 1}


semaphore.run = run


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
    values |= {key: [values[key]] for key in ("device",) if isinstance(values.get(key), str)}
    form = script.as_form(values)
    if not form.is_valid():
        raise SystemExit(f"FAIL {name}: {form.errors.as_text()}")
    data = {key: value for key, value in form.cleaned_data.items() if not key.startswith("_")}
    output = script.run(data, True)
    return "\n".join(entry["message"] for entry in script.messages), output


setup_test_environment()  # pages say which form they show
client.force_login(admin)
lines = {"converged": False, "send": ["ntp server 192.0.2.1"], "rollback": ["no ntp server 192.0.2.1"]}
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
press("PlanPush", f"branch={branch.pk}")
expect("and it means the switches it changed", asked.pop()[2], {"switches": "access-1"})
print("INTENT PASSED")
