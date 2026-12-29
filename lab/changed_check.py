"""Changes made on switches by hand, inside a throwaway NetBox: `manage.py shell < lab/changed_check.py`. Never on a database in
use.

What only a real NetBox can show: that nothing somebody typed on a switch is taken back, that a person accepts it with a click
and somebody else merges it, that the branch says what the switch has, and that a baseline does so for a whole switch. The rules
for one line: tests/test_intent.py.
"""

import os
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import yaml
from core.models import DataFile, DataSource, Job, ObjectType
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Region, Site
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connections
from django.test import Client
from django.test.utils import setup_test_environment
from django.utils import timezone
from extras.models import (
    ConfigContext,
    ConfigTemplate,
    CustomField,
    CustomFieldChoiceSet,
    JournalEntry,
    ScriptModule,
    Tag,
    TaggedItem,
)
from ipam.models import VLAN, Role
from netbox_branching import signals
from netbox_branching.models import Branch
from netbox_branching.utilities import activate_branch
from netops_netbox import approval, device_list, events, follow, preview, proposals, sections, worker
from netops_netbox.models import Endpoint, SwitchPorts
from utilities.exceptions import AbortTransaction

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")
ROOT = Path("/src/tests/example")
PAGE = "/plugins/netops/changed-on-switches/"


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
standard = yaml.safe_load((ROOT / "standards/platforms/ios.yml").read_text(encoding="utf-8"))
ConfigContext.objects.create(name="ios", data=standard)
ConfigContext.objects.create(
    name="all",
    data=yaml.safe_load((ROOT / "standards/contexts/global.yml").read_text(encoding="utf-8")),
)
site = Site.objects.create(name="Harbor", slug="harbor")
base = {
    "site": site,
    "role": DeviceRole.objects.create(name="Access", slug="access"),
    "device_type": DeviceType.objects.create(
        manufacturer=Manufacturer.objects.create(name="Cisco", slug="cisco"),
        model="C9300",
        slug="c9300",
    ),
    "platform": Platform.objects.create(name="ios", slug="ios", config_template=template),
}
choices = CustomFieldChoiceSet.objects.create(name="t", extra_choices=[["dot1x", "x"], ["edge", "x"]])
field = CustomField.objects.create(name="port_template", type="select", choice_set=choices)
field.object_types.set([ObjectType.objects.get_for_model(Interface)])
managed = Tag.objects.create(name=sections.MANAGED, slug=sections.MANAGED)
folder = Path(tempfile.mkdtemp())
approval.ACCESS = folder / "access.yml"
approval.ACCESS.write_text(
    "people:\n  ana: {operator: ana, privileged: ana-adm}\n  bo: {operator: bo, privileged: bo-adm}\n"
)
device_list.SETTINGS = events.SETTINGS = folder / "onboarding.yml"
device_list.SETTINGS.write_text("management_networks: [192.0.2.0/24]\n")
people = {
    name: get_user_model().objects.create_superuser(name, f"{name}@example.org", "x")
    for name in ("ana", "ana-adm", "bo-adm")
}
VLANS = {10: "users", 20: "cameras"}
VLAN.objects.bulk_create([VLAN(site=site, vid=vid, name=name) for vid, name in VLANS.items()])


def switch(name):
    device = Device.objects.create(name=name, **base)
    ports = [
        Interface.objects.create(device=device, name=f"GigabitEthernet1/0/{n}", type="1000base-t")
        for n in range(1, 7)
    ]
    # As a merged baseline leaves it.
    users, cameras = VLAN.objects.filter(site=base["site"], vid__in=VLANS).order_by("vid")
    Interface.objects.filter(device=device).update(mode="access", untagged_vlan=users)
    Interface.objects.filter(pk=ports[1].pk).update(mode="tagged", untagged_vlan=None)
    link = Interface.tagged_vlans.through
    link.objects.bulk_create([link(interface=ports[1], vlan=vlan) for vlan in (users, cameras)])
    TaggedItem.objects.bulk_create(
        [
            TaggedItem(
                content_type=ContentType.objects.get_for_model(Device), object_id=device.pk, tag=managed
            )
        ]
    )
    return Device.objects.get(pk=device.pk)


ACCESS = " switchport access vlan 10\n switchport mode access\n"
PORTS = {n: ACCESS for n in range(1, 7)} | {
    2: " switchport trunk allowed vlan 10,20\n switchport mode trunk\n"
}
clock = timezone.now()


def backup(name, ports=(), vlans=(), by=(), extra=""):
    """What Oxidized would have read of the switch a moment later."""
    global clock
    clock += timezone.timedelta(minutes=1)
    connections.close_all()  # one for each branch so far; a worker gets a new process for each job
    text = f"hostname {name}\nvtp mode transparent\narchive\n path flash:a\n" + extra
    for vid, called in sorted((VLANS | dict(vlans)).items()):
        text += f"vlan {vid}\n" + (f" name {called}\n" if called else "") if called is not None else ""
    for number, lines in (PORTS | dict(ports)).items():
        text += f"interface GigabitEthernet1/0/{number}\n{lines}" if lines is not None else ""
    put(observed, f"configs/{name}.cfg", text)
    put(
        observed,
        f"facts/{name}.yml",
        yaml.safe_dump({"read": clock.isoformat(), "changed_by": list(by)}),
    )
    return follow.run()


def differences(device):
    return {
        head: [(note["state"], note["switch"], note["netbox"]) for note in notes]
        for head, notes in proposals.by_head(
            SwitchPorts.objects.get(device=device).differences, ("switch", "both", "netbox")
        ).items()
    }


def sent(device):
    """The lines a push of everything would send now."""
    found = preview.preview(Device.objects.get(pk=device.pk), "Observed state")
    return found.get("error") or found["send"]


def port(device, number):
    return Interface.objects.get(device=device, name=f"GigabitEthernet1/0/{number}")


def by_hand(device, number):
    return f"interface GigabitEthernet1/0/{number}", device


one, two = switch("access-1"), switch("access-2")
backup("access-1"), backup("access-2")
expect("nothing differs after the baseline", (differences(one), sent(one)), ({}, ""))

# Somebody works on the switch, as everybody here does.
desk = " description desk 12\n switchport access vlan 30\n switchport mode access\n"
backup(
    "access-1",
    {
        1: desk,
        2: " switchport trunk allowed vlan 10,20,30\n switchport mode trunk\n",
        3: ACCESS + " shutdown\n",
    },
    {30: "guests"},
    by=["ana"],
)
G = "interface GigabitEthernet1/0/"
expect(
    "all of it is listed as made on the switch",
    differences(one),
    {
        "vlan 30": [("switch", ["vlan 30"], [])],
        f"{G}1": [
            ("switch", ["description desk 12"], []),
            ("switch", ["switchport access vlan 30"], ["switchport access vlan 10"]),
        ],
        f"{G}2": [
            (
                "switch",
                ["switchport trunk allowed vlan 10,20,30"],
                ["switchport trunk allowed vlan 10,20"],
            )
        ],
        f"{G}3": [("switch", ["shutdown"], [])],
    },
)
expect("and a push takes none of it back", sent(one), "")
note = SwitchPorts.objects.get(device=one).differences[0]
expect("since when and by whom", (note["since"], note["by"]), (clock.isoformat(), ["ana"]))

setup_test_environment()
client = Client(HTTP_HOST="netbox")
client.force_login(people["ana"])


def page(query=""):
    answer = client.get(PAGE + query)
    expect("the page opens", answer.status_code, 200)
    return answer.content.decode()


def boxes(html):
    return re.findall(r'<input type="checkbox" name="pk" value="([^"]+)"', html)


def press(values, button="switch"):
    """Press the button on the page, and run the job as the worker would: its last state and its log."""
    before = set(Job.objects.values_list("pk", flat=True))
    answer = client.post(PAGE, {"pk": values, button: "1"})
    expect("the button leads back to the page", (answer.status_code, answer.url), (302, PAGE))
    job = Job.objects.exclude(pk__in=before).get(name=proposals.AcceptChanges.name)
    wanted = {}
    for value in values:
        pk, saw, head = value.split(" ", 2)
        wanted.setdefault(int(pk), {})[head] = saw
    proposals.AcceptChanges.handle(job, wanted=wanted, choice=button)
    job = Job.objects.get(pk=job.pk)
    return job, "\n".join(entry["message"] for entry in job.log_entries)


html = page()
for text in (
    "access-1",
    "description desk 12",
    "switchport access vlan 10",
    "ana",
    "GigabitEthernet1/0/3",
):
    expect(f"it shows {text}", text in html, True)
expect("not a switch without changes", "access-2" in html, False)
expect("one box per port or VLAN", len(boxes(html)), 4)
expect(
    "the start page counts them",
    "access-1: 4 ports or VLANs" in client.get("/plugins/netops/").content.decode(),
    True,
)
device_page = client.get(one.get_absolute_url()).content.decode()
expect("and the switch's own page", "Changed by hand (4)" in device_page, True)

reader = get_user_model().objects.create_user("reader", "reader@example.org", "x")
client.force_login(reader)
expect("not for everybody", client.get(PAGE).status_code, 403)
expect("nor the button", client.post(PAGE, {"pk": boxes(html)}).status_code, 403)
client.force_login(people["ana"])

# Accept three of the four: port 3 stays in the list.
chosen = [value for value in boxes(html) if not value.endswith("/3")]
job, log = press(chosen)
expect("the job is done", (job.status, log.count("ready: somebody else merges it")), ("completed", 1))
branch = job.object
expect("it leads to the branch, which is ana's", (type(branch), branch.owner), (Branch, people["ana"]))
expect(
    "the branch says what it is",
    "access-1: `interface GigabitEthernet1/0/1: the switch has description desk 12, NetBox nothing`"
    in branch.comments,
    True,
)
expect(
    "main says nothing new",
    (port(one, 1).description, VLAN.objects.filter(vid=30).exists()),
    ("", False),
)
with activate_branch(branch):
    now = port(one, 1)
    expect(
        "the branch says what the switch has",
        (
            now.description,
            now.untagged_vlan.name,
            sorted(v.vid for v in port(one, 2).tagged_vlans.all()),
            port(one, 3).enabled,
        ),
        ("desk 12", "guests", [10, 20, 30], True),
    )
    tags = [tag.slug for tag in VLAN.objects.get(vid=30).tags.all()]
    expect("a VLAN of one switch is not every switch's", tags, [sections.FOUND])
html = page()
expect("it cannot be accepted twice", [value.split(" ", 2)[2] for value in boxes(html)], [f"{G}3"])
expect("it says where it waits", html.count(f'in the branch <a href="{branch.get_absolute_url()}">'), 3)
job, log = press(chosen)
expect("not even with an old page", (job.status, log.count("is in the branch")), ("failed", 3))


def merge(branch, name):
    try:
        Branch.objects.get(pk=branch.pk).merge(user=people[name])
    except PermissionError as why:
        return str(why)
    follow.run()
    return "merged"


expect(
    "ana cannot approve it herself", "somebody else has to merge it" in merge(branch, "ana-adm"), True
)
expect("bo can", merge(branch, "bo-adm"), "merged")
expect("then only port 3 is left", list(differences(one)), [f"{G}3"])
expect("nothing is sent to the switch for it", sent(one), "")
expect("nor to the other one: VLAN 30 is not its", (differences(two), sent(two)), ({}, ""))


def prepared(change, name="work", owner="ana"):
    """A branch with a change in it that nobody merged yet."""
    work = Branch(name=f"{name} {uuid4().hex[:6]}", owner=people[owner])
    work.save(provision=False)
    work.provision(user=people[owner])
    work.refresh_from_db()
    with activate_branch(work), proposals.event_tracking(proposals._request(people[owner], work)):
        change()
    return work


def in_branch(change, name="work", owner="ana", by="bo-adm"):
    """Somebody changes NetBox the usual way: in a branch another person merges."""
    work = prepared(change, name, owner)
    expect("merged", merge(work, by), "merged")
    return work


def set_port(device, number, **values):
    item = port(device, number)
    item.snapshot()
    for key, value in values.items():
        setattr(item, key, value)
    item.save()


# A change from NetBox sends only what it is about: port 3 stays closed, as somebody left it.
in_branch(lambda: set_port(one, 4, description="printer"))
expect(
    "only NetBox's own change is sent",
    sent(one),
    "interface GigabitEthernet1/0/4\n   description printer\n",
)
# Before the push somebody types another one on the switch: nobody's is taken without asking.
NOW = {
    1: desk,
    2: " switchport trunk allowed vlan 10,20,30\n switchport mode trunk\n",
    3: ACCESS + " shutdown\n",
}
backup("access-1", NOW | {4: " description copier\n" + ACCESS}, {30: "guests"}, by=["bo"])
expect(
    "both changed it",
    differences(one)[f"{G}4"],
    [("both", ["description copier"], ["description printer"])],
)
expect("so a push stops and asks", "changed on the switch and in NetBox" in sent(one), True)
html = page(f"?device={one.pk}")
expect("the page marks it", html.count("badge text-bg-orange"), 1)
three, four = boxes(html)
job, log = press([three], "netbox")
expect(
    "NetBox's is never sent over a change on the switch alone",
    (job.status, "so it stays" in log),
    ("failed", True),
)
job, log = press([four], "netbox")
expect("where both changed it a person may choose NetBox's", job.status, "completed")
expect("then a push sends it", sent(one), "interface GigabitEthernet1/0/4\n   description printer\n")
entry = JournalEntry.objects.get()
expect(
    "the switch's journal knows who chose",
    (entry.created_by, "copier" in entry.comments),
    (people["ana"], True),
)
# The push is done, and the next backup shows it.
NOW |= {4: " description printer\n" + ACCESS}
backup("access-1", NOW, {30: "guests"})
expect("after it nothing is left to do", (list(differences(one)), sent(one)), ([f"{G}3"], ""))

# The other way: the switch's value wins, and NetBox's is given up.
in_branch(lambda: set_port(one, 5, description="scanner"))
backup("access-1", NOW | {5: " description label printer\n" + ACCESS}, {30: "guests"})
values = boxes(page())
job, log = press([value for value in values if value.endswith("/5")])
expect("bo merges the switch's", merge(job.object, "bo-adm"), "merged")
expect(
    "both have it now",
    (port(one, 5).description, f"{G}5" in differences(one), sent(one)),
    ("label printer", False, ""),
)
# Taken back in NetBox: the switch still keeps what it has.
accepted = Branch.objects.get(pk=job.object.pk)
accepted.revert(user=people["bo-adm"])
follow.run()
expect("NetBox has its old value again", port(one, 5).description, "scanner")
expect("the switch keeps its own", (differences(one)[f"{G}5"][0][0], sent(one)), ("switch", ""))
expect("the branch may be merged again", f"{G}5" in str(boxes(page())), False)
Branch.objects.get(pk=accepted.pk).delete()

# What changed while the page was open is not accepted unseen.
NOW |= {5: " description label printer\n" + ACCESS}
stale = [value for value in boxes(page()) if value.endswith("/5")]
backup("access-1", NOW | {5: " description label printer 2\n" + ACCESS}, {30: "guests"})
job, log = press(stale)
expect(
    "it has to be looked at again",
    (job.status, "changed again since you looked" in log),
    ("failed", True),
)
expect(
    "a refused job leaves no branch",
    Branch.objects.filter(tags__slug=sections.FOUND, status="ready").count(),
    0,
)
backup("access-1", NOW, {30: "guests"})

# Accepted, but before the merge somebody changes the switch again: merging it is no order to the switch.
AGAIN = NOW | {6: " description lamp\n switchport access vlan 40\n switchport mode access\n shutdown\n"}
backup("access-1", AGAIN, {30: "guests", 40: "voice"}, by=["eve"])
job, log = press([value for value in boxes(page()) if value.endswith(("/6", "vlan 40"))])
expect("port 6 and VLAN 40 are accepted", job.status, "completed")
other = backup("access-2", {3: " switchport access vlan 40\n switchport mode access\n"}, {40: "phones"})
_, log = press([value for value in boxes(page(f"?device={two.pk}")) if value.endswith("/3")])
expect("no second branch makes the same VLAN", "makes VLAN 40 for this site already" in log, True)
backup("access-2")
later = job.object
backup("access-1", NOW, {30: "guests"}, by=["eve"])  # taken back on the switch
with activate_branch(later):
    expect("the branch shows no lines to send", sent(one), "")


def add_to_it():
    set_port(one, 4, description="printer 2")


with activate_branch(later), proposals.event_tracking(proposals._request(people["ana"], later)):
    add_to_it()
expect("bo merges it later", merge(later, "bo-adm"), "merged")
expect(
    "only what a person added to it is sent",
    sent(one),
    "interface GigabitEthernet1/0/4\n   description printer 2\n",
)
expect("the rest is listed as made on the switch", differences(one)[f"{G}6"][0][0], "switch")
expect("and nothing is left to note", SwitchPorts.objects.get(device=one).under_way, {})
Branch.objects.get(pk=later.pk).revert(user=people["bo-adm"])
follow.run()
expect("undone, nothing is sent", (sent(one), port(one, 6).description), ("", ""))
Branch.objects.get(pk=later.pk).delete()

# The worker ends right after a branch was undone: the next look does what was left.
work = in_branch(lambda: set_port(one, 4, description="plan b"))
NOW |= {4: " description plan b\n" + ACCESS}
backup("access-1", NOW, {30: "guests"})
with patch.object(follow, "_follow"):
    Branch.objects.get(pk=work.pk).revert(user=people["bo-adm"])
expect("it was interrupted", list(SwitchPorts.objects.get(device=one).under_way), [str(work.pk)])
expect("even then nothing is sent", sent(one), "")
SwitchPorts.objects.filter(device=one).update(digest="")
follow.run()
expect("nor after the next look", (sent(one), differences(one)[f"{G}4"][0][0]), ("", "switch"))
Branch.objects.get(pk=work.pk).delete()
NOW |= {4: " description printer\n" + ACCESS}
backup("access-1", NOW, {30: "guests"})

# Two people change the VLANs of one trunk in NetBox: a branch from before the other one would take that one's back.
VLAN.objects.bulk_create([VLAN(site=site, vid=vid, name=f"v{vid}") for vid in (61, 62)])
for item in VLAN.objects.filter(vid__in=(61, 62)):
    TaggedItem.objects.bulk_create(
        [
            TaggedItem(
                content_type=ContentType.objects.get_for_model(VLAN),
                object_id=item.pk,
                tag=Tag.objects.get(slug=sections.FOUND),
            )
        ]
    )


def allow(vid):
    trunk = port(one, 2)
    trunk.snapshot()
    trunk.tagged_vlans.add(VLAN.objects.get(vid=vid))
    trunk.save()


slow = prepared(lambda: allow(61), "slow")
quick = in_branch(lambda: allow(62), "quick")
why = merge(slow, "bo-adm")
for text in (
    "access-1 GigabitEthernet1/0/2 was",
    "VLANs 10, 20, 30, 62 there, 10, 20, 30, 61 here",
    "Sync",
):
    expect(f"the older branch is refused: {text}", text in why, True)
Branch.objects.get(pk=slow.pk).delete()
Branch.objects.get(pk=quick.pk).revert(user=people["bo-adm"])
Branch.objects.get(pk=quick.pk).delete()
slow = prepared(lambda: set_port(one, 5, description="slow"), "slow")
quick = in_branch(lambda: set_port(one, 5, description="quick"), "quick")
expect("nor over a description", "description quick there, slow here" in merge(slow, "bo-adm"), True)
Branch.objects.get(pk=slow.pk).delete()
Branch.objects.get(pk=quick.pk).revert(user=people["bo-adm"])
Branch.objects.get(pk=quick.pk).delete()
first, second = (
    prepared(lambda name=name: VLAN(site=site, vid=63, name=name).save(), name)
    for name in ("one", "two")
)
expect("the first VLAN 63 is merged", merge(first, "bo-adm"), "merged")
expect("the second is not", "makes VLAN 63, and its site has one" in merge(second, "bo-adm"), True)
Branch.objects.get(pk=second.pk).delete()
Branch.objects.get(pk=first.pk).revert(user=people["bo-adm"])
Branch.objects.get(pk=first.pk).delete()
follow.run()

# The tag keeps such VLANs from every other switch: it cannot be deleted on main, however somebody tries.
tag = Tag.objects.get(slug=sections.FOUND)
client.post(f"/extras/tags/{tag.pk}/delete/", {"confirm": "true"})
answer = client.delete(f"/api/extras/tags/{tag.pk}/")
expect(
    "the tag stays, and on its VLANs",
    (
        answer.status_code >= 400,
        Tag.objects.filter(pk=tag.pk).exists(),
        VLAN.objects.get(vid=61).tags.count(),
    ),
    (True, True, 1),
)

# A backup that is of no use: the page says so.
SwitchPorts.objects.filter(device=one).update(problem="no ports in this backup")
expect("the page names it", "no ports in this backup" in page(), True)
backup("access-1", NOW, {30: "guests"})
expect("until there is a good one", SwitchPorts.objects.get(device=one).problem, "")

# Names of VLANs, a VLAN and a port that are gone, a port NetBox lacks, a mode it has no word for, a huge trunk.
backup(
    "access-2",
    {
        3: None,
        4: " description uplink\n switchport mode dynamic desirable\n",
        5: " switchport trunk allowed vlan 2-4094\n switchport mode trunk\n",
        6: " switchport mode dot1q-tunnel\n",
        7: " description new card\n switchport trunk allowed vlan 1,10\n switchport mode trunk\n",
    },
    {10: "staff", 20: None},
)
heads = {value.split(" ", 2)[2]: value for value in boxes(page(f"?device={two.pk}"))}
expect("a port that is gone has no box", f"{G}3" in heads, False)
job, log = press([value for head, value in heads.items()])
expect("the rest is taken as far as NetBox can say it", job.status, "completed")
for text in (
    "vlan 10: 1 other switches of the site call it something else, and keep that",
    "vlan 20: stays in NetBox for the switches of the site that have or use it",
    f"{G}5: not accepted: its trunk allows 4088 VLANs that neither the switch nor NetBox has",
    f"{G}6: NetBox has no word for its mode, so it says none",
    f"{G}4: NetBox has no word for its mode, so it says none",
):
    expect(f"it says: {text}", text in log, True)
with activate_branch(job.object):
    expect("its new name", VLAN.objects.get(vid=10).name, "staff")
    expect(
        "the VLAN is tagged",
        [tag.slug for tag in VLAN.objects.get(vid=20).tags.all()],
        [sections.FOUND],
    )
    expect("what NetBox can say of it", (port(two, 4).description, port(two, 4).mode), ("uplink", None))
    new = port(two, 7)
    expect(
        "a new port",
        (new.description, new.type, sorted(v.vid for v in new.tagged_vlans.all())),
        ("new card", "other", [1, 10]),
    )
    expect("no VLAN nobody has", VLAN.objects.filter(vid__gt=30).exclude(vid__in=(61, 62)).count(), 0)
    expect("a refused port is as before", (port(two, 5).mode, port(two, 6).mode), ("access", None))
expect("bo merges it", merge(job.object, "bo-adm"), "merged")
expect("no push follows on that switch", sent(two), "")
expect("nor on another switch, which keeps its own name for the VLAN", sent(one), "")
expect(
    "that is listed there", differences(one)["vlan 10"], [("switch", ["name users"], ["name staff"])]
)

# Port templates: another set of lines is another template, or none.
known = follow.templates(one, one.get_config_context())


def lines(name):
    return "".join(f" {line}\n" for line in sorted(known[name]))


in_branch(lambda: set_port(one, 6, custom_field_data={"port_template": "edge"}))
expect(
    "NetBox's template is sent",
    set(re.findall(r"^   (.+)$", sent(one), re.M)) >= known["edge"] - {"name staff"},
    True,
)
NOW |= {6: ACCESS + lines("edge")}
backup("access-1", NOW, {30: "guests", 10: "staff"})
expect("it is there", (f"{G}6" in differences(one), sent(one)), (False, ""))
NOW |= {
    6: ACCESS + lines("edge").replace(sorted(known["edge"])[0], "storm-control broadcast level 1.00")
}
backup("access-1", NOW, {30: "guests", 10: "staff"})
job, log = press([value for value in boxes(page()) if value.endswith("/6")])
expect("lines of no template are left to the switch", "it has none now" in log, True)
expect("bo merges that", merge(job.object, "bo-adm"), "merged")
expect("and nothing is taken back", (f"{G}6" in differences(one), sent(one)), (False, ""))

# A person who may not change this port.
job, log = press([value for value in boxes(page()) if value.endswith("/3")])
expect("port 3 is accepted at last", job.status, "completed")
job.object.delete()

# Descriptions from what is plugged in: one branch, only for ports without one, never over what somebody typed.
for mac, number, name, kind in (
    ("00:00:5e:00:53:01", 1, "door", "camera"),
    ("00:00:5e:00:53:02", 6, "gate", "camera"),
    ("00:00:5e:00:53:03", 3, "yard", "camera"),
):
    item = port(one, number)
    Endpoint.objects.create(
        mac=mac,
        switch="access-1",
        port=item.name,
        interface=item,
        vlan=10,
        kind=kind,
        first_seen=clock,
        since=clock,
        asset=Device.objects.create(name=name, **base),
    )
events._neighbors = lambda: [
    ("access-1", f"GigabitEthernet1/0/{n}", "SW: ", "core-1.example.net", "Te1/1") for n in (2,)
]
events.cache.set(events.READ, True, None)
suggested = {
    Interface.objects.get(pk=pk).name.rsplit("/", 1)[1]: text
    for pk, text in events.suggestions().items()
}
expect(
    "suggestions: not where somebody wrote one, nor where the switch was changed by hand",
    suggested,
    {"2": "SW: core-1 Te1/1", "6": "CAM: gate"},
)
os.environ["NETDISCO_DSN"] = "stand-in"  # the form asks only whether there is one
script = ScriptModule.objects.get(file_path="netops.py").module_scripts["SuggestDescriptions"]()
script.request = proposals._request(people["ana"])
before = Job.objects.filter(name=proposals.DescribePorts.name).count()
text = script.run({"site": None}, False)
expect(
    "without commit it only lists them",
    ("CAM: gate" in text, Job.objects.filter(name=proposals.DescribePorts.name).count()),
    (True, before),
)
job = proposals.DescribePorts.enqueue(user=people["ana"], site=site.pk)
proposals.DescribePorts.handle(job, site=site.pk)
job = Job.objects.get(pk=job.pk)
expect("the branch is made", (job.status, port(one, 6).description), ("completed", ""))
with activate_branch(job.object):
    expect(
        "with the descriptions",
        (port(one, 6).description, port(one, 2).description),
        ("CAM: gate", "SW: core-1 Te1/1"),
    )
again = proposals.DescribePorts.enqueue(user=people["ana"], site=None)
proposals.DescribePorts.handle(again, site=None)
again = Job.objects.get(pk=again.pk)
expect(
    "one such branch at a time",
    (again.status, "still open" in str(again.log_entries)),
    ("failed", True),
)
expect("bo merges the descriptions", merge(job.object, "bo-adm"), "merged")
expect("they go out with the next push", "description CAM: gate" in sent(one), True)
NOW |= {
    2: " description SW: core-1 Te1/1\n" + NOW[2],
    6: " description CAM: gate\n" + NOW[6],
}
backup("access-1", NOW, {30: "guests", 10: "staff"})
expect("and are there after it", sent(one), "")

# Undoing a merge is no way to push: the switch keeps what it got, and somebody decides.
work = in_branch(lambda: set_port(one, 4, description="plotter"))
backup("access-1", NOW | {4: " description plotter\n" + ACCESS}, {30: "guests", 10: "staff"})
expect("pushed", sent(one), "")
Branch.objects.get(pk=work.pk).revert(user=people["bo-adm"])
follow.run()
expect("NetBox is back at the old value", port(one, 4).description, "printer")
expect(
    "the switch is not",
    (differences(one)[f"{G}4"], sent(one)),
    ([("switch", ["description plotter"], ["description printer"])], ""),
)
Branch.objects.get(pk=work.pk).delete()

# Nor through what only follows from it: ana's new VLAN is undone, and bo's port loses it in NetBox with that.
made = in_branch(lambda: VLAN(site=site, vid=50, name="labs").save(), "labs")
used = in_branch(lambda: set_port(one, 4, untagged_vlan=VLAN.objects.get(vid=50)), "desk")
IN_LABS = NOW | {4: " description printer\n" + ACCESS.replace("10", "50")}
FOUND = {30: "guests", 10: "staff", 50: "labs"}
backup("access-1", IN_LABS, FOUND)
expect("both are on the switch", (sent(one), sent(two)), ("", "vlan 50\n   name labs\n"))
who = {head: merge["name"] for head, merge in preview.approved(one).items()}
expect("a plan can say where they come from", (who["vlan 50"], who[f"{G}4"]), (made.name, used.name))
in_branch(lambda: set_port(one, 5, enabled=False), "off")
Branch.objects.get(pk=made.pk).revert(user=people["bo-adm"])
follow.run()
expect("NetBox lost the port's VLAN too", port(one, 4).untagged_vlan, None)
expect(
    "the switch keeps both, and they are listed as its own",
    (differences(one)["vlan 50"], differences(one)[f"{G}4"]),
    ([("switch", ["vlan 50"], [])], [("switch", ["switchport access vlan 50"], [])]),
)
expect("what waits for a push goes on waiting", sent(one), f"{G}5\n   shutdown\n")
expect("the other switch, which never had it, gets nothing", sent(two), "")

# What follows from a change is part of it, for whoever looks at the branch and for a push of only this branch.
NOW |= {4: IN_LABS[4], 5: NOW[5] + " shutdown\n"}
backup("access-1", NOW, FOUND)
Interface.objects.filter(pk=port(one, 6).pk).update(custom_field_data={"port_template": "dot1x"})
phones = Role.objects.create(name="Voice", slug="voice")
VLAN.objects.filter(vid=20).update(role=phones)
NOW |= {6: " description CAM: gate\n" + ACCESS + lines("dot1x") + " switchport voice vlan 20\n"}
SwitchPorts.objects.filter(device=one).update(agreed="", digest="")  # as if a merged branch had said so
READY = "dot1x system-auth-control\naaa authentication dot1x default group radius\n"
backup("access-1", NOW, FOUND, extra=READY)
expect(
    "a phone on port 6, and both have the same", (f"{G}6" in differences(one), sent(one)), (False, "")
)


def renumber():
    """The phones move to the guests' VLAN, and the cameras' VLAN gets another number."""
    for vid, values in ((20, {"vid": 21, "role": None}), (30, {"role": phones})):
        item = VLAN.objects.get(vid=vid)
        item.snapshot()
        for key, value in values.items():
            setattr(item, key, value)
        item.save()


work = prepared(renumber, "numbers")
in_branch(lambda: set_port(one, 3, description="hall"), "hall")
NOW |= {3: NOW[3] + " description hall\n"}
backup("access-1", NOW, FOUND, extra=READY)  # and that is pushed
with activate_branch(work):
    found = preview.preview(Device.objects.get(pk=one.pk), "Observed state")
    expect(
        "the branch shows the ports of these VLANs",
        (found.get("error") or found["send"]).splitlines(),
        [
            "vlan 21",
            "   name cameras",
            f"{G}2",
            "   switchport trunk allowed vlan add 21",
            "   switchport trunk allowed vlan remove 20",
            f"{G}6",
            "   switchport voice vlan 30",
            "no vlan 20",
        ],
    )
    expect("nothing of it is called another branch's", found["waiting"], [])
    expect(
        "it says that NetBox moved on",
        f"changed in NetBox since this branch got its copy: {G}3. Sync the branch" in found["know"][0],
        True,
    )
expect("merged", merge(work, "bo-adm"), "merged")
heads = preview.heads(work, one)
expect("a push of only this branch has them", {"vlan 21", f"{G}2", f"{G}6"} <= heads, True)
expect("and not the port of the other", f"{G}3" in heads, False)
expect(
    "a plan says whose they are",
    {preview.approved(one)[head]["name"] for head in ("vlan 21", f"{G}2", f"{G}6")},
    {work.name},
)
Branch.objects.get(pk=work.pk).revert(user=people["bo-adm"])
follow.run()
expect("undone before it was pushed, nothing of it is sent", sent(one), "")

# The first day of a switch: NetBox knew something about it, and the switch wins.
three = switch("access-3")
TaggedItem.objects.filter(object_id=three.pk).delete()
Interface.objects.filter(pk=port(three, 1).pk).update(description="lobby")
Interface.objects.filter(pk=port(three, 2).pk).update(description="old uplink")
FIRST = {
    2: " description uplink\n switchport trunk allowed vlan 10,40\n switchport mode trunk\n",
    3: " switchport access vlan 40\n",
    4: ACCESS + " shutdown\n",
}


def baseline(*devices):
    job = proposals.Baseline.enqueue(user=people["ana"], devices=[device.pk for device in devices])
    proposals.Baseline.handle(job, devices=[device.pk for device in devices])
    job = Job.objects.get(pk=job.pk)
    return job, "\n".join(entry["message"] for entry in job.log_entries)


def cloudvision():
    eos = Platform.objects.create(name="eos", slug="eos", config_template=template)
    data = yaml.safe_load((ROOT / "standards/platforms/eos.yml").read_text(encoding="utf-8"))
    context = ConfigContext.objects.create(name="eos", data=data)
    context.platforms.set([eos])
    ConfigContext.objects.get(name="ios").platforms.set([base["platform"]])
    Device.objects.filter(pk=three.pk).update(platform=eos, serial="")
    agent = "daemon TerminAttr\n   exec /usr/bin/TerminAttr -cvaddr=cv:9910\n"
    put(observed, "configs/access-3.cfg", "hostname access-3\n" + agent)
    put(observed, "facts/access-3.yml", yaml.safe_dump({"read": clock.isoformat()}))


for what, before in (
    ("no configs/access-3.cfg in data source", lambda: None),
    (
        "its last backup is from",
        lambda: (
            backup("access-3", FIRST),
            put(observed, "facts/access-3.yml", yaml.safe_dump({"read": "2026-01-01T00:00:00+00:00"})),
        ),
    ),
    (
        "NetBox has no serial number for it yet",
        lambda: put(
            observed,
            "facts/access-3.yml",
            yaml.safe_dump({"read": clock.isoformat(), "serial": "OTHER"}),
        ),
    ),
    (
        "its backup came from serial number OTHER, NetBox has MINE",
        lambda: Device.objects.filter(pk=three.pk).update(serial="MINE"),
    ),
    ("CloudVision manages this switch", cloudvision),
):
    before()
    job, log = baseline(three, one)
    expect(f"no baseline: {what}", (job.status, f"access-3: {what}" in log), ("failed", True))
expect("nor a second one", "access-1: has its baseline already" in log, True)
Device.objects.filter(pk=three.pk).update(platform=base["platform"])
backup("access-3", FIRST, {10: "people", 20: None, 40: "voice"})
job, log = baseline(three, one)
branch = job.object
expect("the baseline is made", (job.status, branch.owner), ("completed", people["ana"]))
expect("it says for which switch", "- access-3: as it was on" in branch.comments, True)
for text in (
    f"this stays different: {G}1: the switch has nothing, NetBox description lobby",
    "this stays different: vlan 10: the switch has name people, NetBox name staff",
):
    expect(f"it says: {text}", text in log, True)
expect("main is as before", three.tags.exists() or port(three, 4).enabled is False, False)
with activate_branch(branch):
    expect(
        "the branch says what the switch has",
        (
            port(three, 1).description,
            port(three, 2).description,
            sorted(v.vid for v in port(three, 2).tagged_vlans.all()),
            (port(three, 3).mode, port(three, 3).untagged_vlan.name),
            port(three, 4).enabled,
            VLAN.objects.get(vid=10).name,
        ),
        ("lobby", "uplink", [10, 40], ("access", "voice"), False, "staff"),
    )
    expect("and that NetBox may push to it", [str(tag) for tag in three.tags.all()], [sections.MANAGED])
job, log = baseline(three)
expect("one baseline at a time", f"access-3: its baseline waits in the branch {branch}" in log, True)
waited = sent(one), sent(two)
expect("bo merges the baseline", merge(branch, "bo-adm"), "merged")
expect("nothing is sent because of it", sent(three), "")
expect("and what waited for the others still does", (sent(one), sent(two)), waited)
expect(
    "what NetBox keeps is in the list",
    differences(three),
    {
        "vlan 10": [("switch", ["name people"], ["name staff"])],
        "vlan 62": [("switch", [], ["vlan 62"])],  # the others still wait for it
        f"{G}1": [("switch", [], ["description lobby"])],
    },
)
values = [value for value in boxes(page(f"?device={three.pk}"))]
job, log = press(values, "netbox")
expect(
    "a description the switch has not may be sent, another name of a VLAN not",
    (job.status, "vlan 10: only the switch was changed, so it stays" in log, sent(three)),
    ("completed", True, "interface GigabitEthernet1/0/1\n   description lobby\n"),
)
scripts = ScriptModule.objects.get(file_path="netops.py").module_scripts
script = scripts["Baseline"]()
script.request = proposals._request(people["ana"])
before = Job.objects.filter(name=proposals.Baseline.name).count()
for commit, jobs in ((False, 0), (True, 1)):
    script.run({"device": [three]}, commit)
    count = Job.objects.filter(name=proposals.Baseline.name).count() - before
    expect(f"the form with commit {commit}", count, jobs)


# A branch has a copy of the standard that is as old as the branch. What it shows follows the one on main, as the push will.
work = prepared(lambda: set_port(one, 6, description="lamp"))
with activate_branch(work):
    expect("a branch shows its lines", sent(one), f"{G}6\n   description lamp\n")
    ConfigContext.objects.using("default").filter(name="ios").update(
        data=standard | {"standard": standard["standard"] | {"push": ["vlans"]}}
    )
    expect("the standard was changed meanwhile: ports are not pushed any more", sent(one), "")
ConfigContext.objects.filter(name="ios").update(data=standard)


def move(with_vlans):
    """To a site and a role that only this branch has."""
    region = Region.objects.create(name="North", slug="north")
    place = Site.objects.create(name="Quay", slug="quay", region=region)
    role = DeviceRole.objects.create(name="Desk", slug="desk", parent=base["role"])
    item = Device.objects.get(pk=one.pk)
    item.snapshot()
    item.site, item.role, item.description = place, role, "moved"
    item.save()
    set_port(one, 6, description="lamp")
    for vlan in VLAN.objects.filter(site=site) if with_vlans else ():
        (new := VLAN(site=place, vid=vlan.vid, name=vlan.name, role=vlan.role)).save()
        new.tags.set(vlan.tags.all())
        for item in Interface.objects.filter(device=one, untagged_vlan=vlan):
            set_port(one, item.name.rsplit("/", 1)[1], untagged_vlan=new)
        for item in Interface.objects.filter(device=one, tagged_vlans=vlan):
            item.tagged_vlans.add(new), item.tagged_vlans.remove(vlan)


with activate_branch(prepared(lambda: move(True))):
    expect(
        "the branch of a move shows its lines too, with the VLAN that still waits",
        sent(one),
        f"vlan 62\n   name v62\n{G}6\n   description lamp\n",
    )
with activate_branch(prepared(lambda: move(False))):
    expect("and that the new site lacks its VLANs", "VLAN 10 is still used by" in sent(one), True)
# Somebody gives the switch a config template of its own, which nobody reviewed.
own = ConfigTemplate.objects.create(name="made in NetBox", template_code="hostname x")
Device.objects.filter(pk=one.pk).update(config_template=own)
expect("nothing is worked out with it", "has the config template made in NetBox" in sent(one), True)
Device.objects.filter(pk=one.pk).update(config_template=None)
# A switch that is deleted in a branch is still there for everybody else.
noted = SwitchPorts.objects.values_list("agreed", flat=True)
places = Endpoint.objects.filter(interface__device=one).order_by("mac").values_list("mac", "interface")
kept = noted.get(device=one), list(places)
expect("there is something to lose", all(kept), True)
prepared(lambda: Device.objects.get(pk=one.pk).delete())
expect(
    "nothing NetBox noted about it is lost before the merge",
    (noted.get(device=one), list(places)),
    kept,
)


class Backup(BaseHTTPRequestHandler):
    """Oxidized as its sidecar shows it: one call, and it knows access-3 only."""

    def do_POST(self):
        known = self.path == "/node/next/access-3.json"
        self.send_response(200 if known else 500)
        self.end_headers()

    def log_message(self, *args):
        pass


def read(device, url):
    script = scripts["RefreshEndpoints"]()
    script.request = proposals._request(people["ana"])
    settings.PLUGINS_CONFIG["netops_netbox"]["backup_trigger"] = url
    done = {"status": "success", "output": [], "task": 1, "url": "/"}
    with (
        patch("netops_netbox.semaphore.run", return_value=done),
        patch("netops_netbox.jobs.run", return_value={}),
    ):
        script.run({"device": device}, True)
    return " | ".join(message["message"] for message in script.messages)


sidecar = HTTPServer(("127.0.0.1", 0), Backup)
threading.Thread(target=sidecar.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{sidecar.server_port}"
log = read(three, url)
expect("a switch is read at once", f"?device={three.pk})" in log and "is up to date" in log, True)
expect("one the backup does not know", "the backup does not know it" in read(one, url), True)
sidecar.shutdown()
sidecar.server_close()
log = read(three, url)
expect("without a backup the rest goes on", "does not answer" in log and "is up to date" in log, True)


def check(status, output, **data):
    script = scripts["Check"]()
    script.request = proposals._request(people["ana"])
    done = {"status": status, "output": output, "task": 1, "url": "/"}
    with patch("netops_netbox.semaphore.run", return_value=done) as started:
        text = script.run({"what": "onboard_check"} | data, True)
    said = " | ".join(message["message"] for message in script.messages)
    return text, said, [call.args[:3] for call in started.call_args_list]


answer = ['    "outcome.stdout": "{\\"skipped\\": {\\"sw9\\": \\"no address\\"}}"']
expect(
    "an import can be looked at here",
    check("success", answer),
    ("skipped:\n  sw9: no address\n", "", [("NetOps", "onboard_check", {})]),
)
expect(
    "also when it found something",
    check("error", answer)[:2],
    ("skipped:\n  sw9: no address\n", "Something in this needs a person."),
)
expect(
    "or why it did not work",
    check("error", ["refused: no login"])[1],
    "Did not work: `no login`",
)
expect(
    "one router has to be chosen",
    check("success", answer, what="ion_status")[1:],
    ("Choose the router too.", []),
)
expect(
    "and is named to the job",
    check("success", answer, what="ion_status", device=three)[2],
    [("NetOps", "ion_status", {"asset": "access-3"})],
)


# What a network nobody documented is like.
def fresh(name):
    device = switch(name)
    TaggedItem.objects.filter(object_id=device.pk, content_type__model="device").delete()
    return Device.objects.get(pk=device.pk)


def first_day(*devices):
    job, said = baseline(*devices)
    expect("a baseline is made", (job.status, bool(job.object)), ("completed", True))
    expect("and merged", merge(job.object, "bo-adm"), "merged")
    return said


wide = " switchport trunk allowed vlan 2-500\n switchport mode trunk\n"
site = Site.objects.create(name="Pier", slug="pier")
base["site"] = site
VLAN.objects.bulk_create([VLAN(site=site, vid=vid, name=name) for vid, name in VLANS.items()])
six, seven, eight = fresh("pier-1"), fresh("pier-2"), fresh("pier-3")
backup("pier-1", {5: " description to core\n" + wide})
backup("pier-2")
expect("a switch without a baseline is named", "without a baseline" in page(), True)
said = first_day(six, seven)
expect(
    "its wide trunk is left to the switch", "so its mode and VLANs are left to the switch" in said, True
)
expect("but its description is NetBox's", port(six, 5).description, "to core")
in_branch(lambda: set_port(six, 5, description="to core, room 2"))
expect(
    "so that one can be changed",
    sent(six),
    f"{G}5\n   description to core, room 2\n",
)
backup("pier-1", {5: " description to core, room 2\n" + wide})

# A new VLAN waits for two switches. What becomes of it on one of them, or on a third, takes it from nobody.
in_branch(lambda: VLAN(site=site, vid=50, name="sensors").save(), name="CHG-50")
fifty = "vlan 50\n   name sensors\n"
expect("both wait for the new VLAN", (sent(six), sent(seven)), (fifty, fifty))
FIVE = {5: " description to core, room 2\n" + wide}
backup("pier-1", FIVE, {50: "sensors"})
backup("pier-1", FIVE, by=["ana"])
expect("somebody takes it off one of them", sent(six), "")
job, log = press([value for value in boxes(page(f"?device={six.pk}")) if value.endswith("vlan 50")])
expect(
    "nobody can accept that yet",
    "it still waits for a push to pier-2: push it there first" in log,
    True,
)
backup("pier-3")
said = first_day(eight)
expect("nor does the baseline of a third switch take it away", sent(seven), fifty)
backup("pier-2", vlans={50: "sensors"})
follow.run()
job, log = press([value for value in boxes(page(f"?device={six.pk}")) if value.endswith("vlan 50")])
expect("once it is there it can be accepted", merge(job.object, "bo-adm"), "merged")
expect("and nobody is to lose or get it", (sent(six), sent(seven), sent(eight)), ("", "", ""))

# Two changes of one port, the first of them not pushed yet: the plan names both, and who approved each.
in_branch(lambda: set_port(seven, 3, untagged_vlan=VLAN.objects.get(site=site, vid=20)), name="CHG-1")
in_branch(lambda: set_port(seven, 3, description="desk 3"), name="CHG-2")
named = preview.approved(Device.objects.get(pk=seven.pk))[f"{G}3"]
expect(
    "the plan of the second names the first",
    ("CHG-2" in named["name"], ["CHG-1" in other["name"] for other in named["also"]]),
    (True, [True]),
)
backup(
    "pier-2",
    {3: " description desk 3\n switchport access vlan 20\n switchport mode access\n"},
    {50: "sensors"},
)
in_branch(lambda: set_port(seven, 3, description="desk 4"), name="CHG-3")
named = preview.approved(Device.objects.get(pk=seven.pk))[f"{G}3"]
expect("what was pushed is not named again", ("CHG-3" in named["name"], "also" in named), (True, False))

# A port with the wrong name in NetBox, off there and in use on the switch.
extra = Interface.objects.create(device=eight, name="Gi1/0/9", type="1000base-t")
Interface.objects.filter(pk=extra.pk).update(enabled=False)
backup("pier-3", {9: " description printer\n switchport access vlan 20\n switchport mode access\n"})


def rename():
    item = Interface.objects.get(pk=extra.pk)
    item.snapshot()
    item.name = "GigabitEthernet1/0/9"
    item.save()


in_branch(rename)
expect("its right name does not switch it off", sent(eight), "")
expect("what differs is the switch's", {state for state, *_ in differences(eight)[f"{G}9"]}, {"switch"})

# Oxidized reads the switch while the push still looks at it, and nothing new comes after that: the backup counts.
STICKER = "switchport access vlan 10\n switchport mode access\n"
in_branch(lambda: set_port(seven, 5, description="till"), name="CHG-4")
THREE = {3: " description desk 4\n switchport access vlan 20\n switchport mode access\n"}
backup("pier-2", THREE, {50: "sensors"})
TILL = THREE | {5: " description till\n " + STICKER}
backup("pier-2", TILL, {50: "sensors"})
rows = SwitchPorts.objects.filter(device=seven)
rows.update(pushed=clock + timezone.timedelta(seconds=30), digest="")
follow.run()
expect("a backup that has what the push did is from after it", rows.get().pushed, None)
in_branch(lambda: set_port(seven, 5, description="till 2"), name="CHG-5")
backup("pier-2", TILL | {5: " description till 2\n " + STICKER}, {50: "sensors"})
rows.update(pushed=clock + timezone.timedelta(minutes=2), digest="")
backup("pier-2", TILL, {50: "sensors"})
expect("one from before it is not", (bool(rows.get().pushed), differences(seven)), (True, {}))


# The merge page starts with a dry run unless somebody ticks *Commit changes*. It is no merge: NetBox did not take anything.
def dry(branch, act="merge"):
    try:
        getattr(Branch.objects.get(pk=branch.pk), act)(user=people["bo-adm"], commit=False)
    except AbortTransaction:
        pass


backup("pier-3", {2: PORTS[2], 6: " description by hand\n" + ACCESS}, by=["ana"])
job, log = press([value for value in boxes(page(f"?device={eight.pk}")) if value.endswith("/6")])
dry(job.object)
expect("a dry run merges nothing", Branch.objects.get(pk=job.object.pk).status, "ready")
other = in_branch(lambda: set_port(eight, 5, description="lamp"), name="CHG-6")
expect("and orders nothing", sent(eight), f"{G}5\n   description lamp\n")
expect("what somebody typed stays listed", differences(eight)[f"{G}6"][0][0], "switch")
dry(other, "revert")
desk = in_branch(lambda: set_port(eight, 4, description="desk"), name="CHG-7")
expect(
    "nor does a dry run of taking a merge back lose an order",
    sent(eight),
    f"{G}4\n   description desk\n{G}5\n   description lamp\n",
)

# The worker is killed while it merges what somebody accepted. NetBox has nothing of that, so the next merge does not make it an order.
taken = Branch.objects.get(pk=job.object.pk)
follow._starting(None, taken, signals.pre_merge)
Branch.objects.filter(pk=taken.pk).update(status="merging")
Job.objects.create(
    name="Merge branch", object=taken, status="running", queue_name="default", job_id=uuid4()
)
worker.put_right(["default"])
expect("a merge that was cut off can be made again", Branch.objects.get(pk=taken.pk).status, "ready")
in_branch(lambda: set_port(eight, 3, description="scale"), name="CHG-8")
expect("nothing somebody typed is taken back", f"{G}6" in sent(eight), False)
expect("it stays listed", differences(eight)[f"{G}6"][0][0], "switch")

# The worker is killed right after a revert was written, before the branch says so. NetBox has its old value; the switch keeps its own.
backup("pier-3", {2: PORTS[2], 4: " description desk\n" + ACCESS, 6: " description by hand\n" + ACCESS})
expect("what was pushed is the same on both", f"{G}4" in differences(eight), False)
signals.post_revert.disconnect(dispatch_uid="netops_follow_reverted")
Branch.objects.get(pk=desk.pk).revert(user=people["bo-adm"])
signals.post_revert.connect(follow._reverted, dispatch_uid="netops_follow_reverted")
Branch.objects.filter(pk=desk.pk).update(status="reverting")
worker.put_right(["default"])
in_branch(lambda: set_port(eight, 1, description="till"), name="CHG-9")
expect("a revert that was cut off is no order", f"{G}4" in sent(eight), False)
expect("it is listed as made on the switch", differences(eight)[f"{G}4"][0][0], "switch")
expect("the change after it is one", f"{G}1\n   description till" in sent(eight), True)

# An accepted change that waits for its merge, while the same port goes on: another change is pushed, and an engineer undoes that by hand.
nine = switch("pier-4")
HERE = dict(PORTS)


def there(**more):
    HERE.update({int(number.strip("p")): lines for number, lines in more.items()})
    backup("pier-4", HERE)


there(p5=" description desk 5\n" + ACCESS)
job, log = press([value for value in boxes(page(f"?device={nine.pk}")) if value.endswith("/5")])
in_branch(lambda: set_port(nine, 5, enabled=False), name="CHG-10")
expect("the other change is sent", sent(nine), f"{G}5\n   shutdown\n")
there(p5=" description desk 5\n" + ACCESS + " shutdown\n")
there(p5=" description desk 5\n" + ACCESS)
expect("somebody turned it on again", (sent(nine), differences(nine)[f"{G}5"][-1][0]), ("", "switch"))
expect("then the accepted one is merged", merge(job.object, "bo-adm"), "merged")
expect("it does not turn the port off again", sent(nine), "")
expect("that stays listed", differences(nine)[f"{G}5"], [("switch", [], ["shutdown"])])


# The worker is killed right after a merge was written, before the branch says so.
def cut(branch):
    signals.post_merge.disconnect(dispatch_uid="netops_follow_merged")
    Branch.objects.get(pk=branch.pk).merge(user=people["bo-adm"])
    signals.post_merge.connect(follow._merged, dispatch_uid="netops_follow_merged")
    Branch.objects.filter(pk=branch.pk).update(status="merging")
    worker.put_right(["default"])
    follow.run()


there(p6=ACCESS.replace("10", "20"))
job, log = press([value for value in boxes(page(f"?device={nine.pk}")) if value.endswith("/6")])
there(p6=ACCESS)
cut(job.object)
expect("NetBox has what was accepted", port(nine, 6).untagged_vlan.vid, 20)
expect("which is no order, for the switch has something else by now", sent(nine), "")
expect("it is listed", differences(nine)[f"{G}6"][0][0], "switch")
work = prepared(lambda: set_port(nine, 4, custom_field_data={"port_template": "edge"}), name="CHG-11")
cut(work)
there(p4=ACCESS + " spanning-tree guard root\n")
expect(
    "what is typed after the merge of a first port template is not removed",
    "no spanning-tree guard root" in sent(nine),
    False,
)

# A dry run of taking a merge back, and then the standard changes: that is still a change to send.
work = in_branch(lambda: set_port(nine, 3, custom_field_data={"port_template": "edge"}), name="CHG-12")
there(p3=ACCESS + lines("edge"), p4=ACCESS + lines("edge"))
expect("the port has its template", f"{G}3" in sent(nine), False)
dry(work, "revert")
edge = "standards/ports/ios/edge.j2"
old = DataFile.objects.get(source=standards, path=edge).data_as_string
put(standards, edge, old + " storm-control broadcast level 1.00\n")
follow.run()
expect(
    "the standard's new line is sent",
    f"{G}3\n   storm-control broadcast level 1.00" in sent(nine),
    True,
)
put(standards, edge, old)
follow.run()

# A job pushes, the switch counts down, and Oxidized reads it meanwhile. Then the switch takes the change back.
in_branch(lambda: set_port(nine, 1, description="counter"), name="CHG-13")
told = client.patch(
    f"/api/plugins/netops/agreed/{nine.pk}/", {"counting": 7}, content_type="application/json"
)
expect("the job tells NetBox before it sends", told.status_code, 200)
real, clock = clock, timezone.now()
there(p1=" description counter\n" + ACCESS)
there(p1=ACCESS)
clock = real
there()
expect("the change still waits for a push", f"{G}1\n   description counter" in sent(nine), True)
states = [
    note["state"] for note in SwitchPorts.objects.get(device=nine).differences if note["on"] == f"{G}1"
]
expect("it is listed as NetBox's", states, ["netbox"])
print("CHANGED PASSED")
