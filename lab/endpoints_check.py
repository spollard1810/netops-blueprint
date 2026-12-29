"""Endpoint tracking inside a throwaway NetBox: `manage.py shell < lab/endpoints_check.py`. Never on a database in use.

Refuses to run when NetBox already holds devices.
"""

from datetime import UTC, datetime, timedelta

from core.models import ObjectChange
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from extras.models import CustomField
from netbox_branching.utilities import get_tables_to_replicate
from netops_netbox import jobs
from netops_netbox.models import Endpoint
from netops_netbox.sync import apply, identify, unconfirmed

from netops_inventory import endpoints

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")

CAM, PC, NEW = "00:40:8c:00:00:01", "00:50:56:00:00:02", "00:50:56:00:00:03"
start = timezone.now()
site = Site.objects.create(name="Harbor", slug="harbor")
role = DeviceRole.objects.create(name="Access", slug="access")
maker = Manufacturer.objects.create(name="Acme", slug="acme")
kind = DeviceType.objects.create(manufacturer=maker, model="S1", slug="s1")
field = CustomField.objects.create(name="cam_mac", type="text")
field.object_types.set([field.object_types.model.objects.get(app_label="dcim", model="device")])


def device(name, ports=(), **values):
    item = Device.objects.create(name=name, site=site, role=role, device_type=kind, **values)
    for port in ports:
        Interface.objects.create(device=item, name=port, type="1000base-t")
    return item


sw1, sw2 = device("sw1", ["Gi1", "Gi2"]), device("sw2", ["Gi1", "Gi2"])
camera = device("dock-camera", custom_field_data={"cam_mac": "0040.8C00.0001"})


def seen(mac, switch, port, minutes=0, **values):
    return {
        "mac": mac,
        "switch": switch,
        "port": port,
        "vlan": 10,
        "seen": start + timedelta(minutes=minutes),
        **values,
    }


def at(minutes):
    return start + timedelta(minutes=minutes)


def run(*rows, minutes=0, polled=("sw1", "sw2")):
    return apply(rows, source="netdisco", uplinks={("sw1", "Up1")}, polled=polled, now=at(minutes))


def writes(queries):
    return [q["sql"] for q in queries if q["sql"].split()[0] in ("INSERT", "UPDATE", "DELETE")]


def history(endpoint):
    return ObjectChange.objects.filter(
        changed_object_id=endpoint.pk, changed_object_type__model="endpoint"
    ).count()


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label)


def counts(**values):
    return {"new": 0, "moved": 0, "changed": 0, "missing": 0, "stale": 0, "forgotten": 0} | values


cam, pc = seen(CAM, "sw1", "Gi1", ip="192.0.2.50"), seen(PC, "sw2", "Gi2", hostname="pc-2")
expect("first run stores both", run(cam, pc, seen(CAM, "sw1", "Up1", 1)), counts(new=2))
row = Endpoint.objects.get(mac=CAM)
expect(
    "camera is linked to its record, switch and port",
    (row.kind, row.asset, row.device, str(row.interface)),
    ("camera", camera, sw1, "Gi1"),
)

with CaptureQueriesContext(
    connection,
) as queries:
    expect("unchanged run reports nothing", run(cam, pc, minutes=15), counts())
expect("unchanged run writes nothing", writes(queries), [])
row.refresh_from_db()
expect(
    "the source, its time, ours and the grounds",
    (row.source, row.observed, row.collected, row.basis),
    ("netdisco", at(0), at(0), endpoints.DIRECT),
)

polled_again = (
    seen(CAM, "sw1", "Gi1", 20, ip="192.0.2.50"),
    seen(PC, "sw2", "Gi2", 20, hostname="pc-2"),
)
updated = row.last_updated
with CaptureQueriesContext(connection) as queries:
    expect("a later sighting in the same place is no change", run(*polled_again, minutes=21), counts())
expect("it moves the times in one statement", [q.split()[0] for q in writes(queries)], ["UPDATE"])
row.refresh_from_db()
expect("observed by the switch, collected by us", (row.observed, row.collected), (at(20), at(21)))
expect("without history or an update mark", (history(row), row.last_updated), (0, updated))

bare = seen(CAM, "sw1", "Gi1", 22)
expect("an address no longer reported", run(bare, polled_again[1], minutes=23), counts(changed=1))
row.refresh_from_db()
expect(
    "is kept, marked as only the last known",
    (str(row.ip.ip), row.retained, row.shown_ip.endswith("(last known)"), row.fresh("ip")),
    ("192.0.2.50", "ip", True, ""),
)
expect("the same again changes nothing", run(bare, polled_again[1], minutes=23), counts())
expect("reported again", run(cam, pc, minutes=24), counts(changed=1))
row.refresh_from_db()
expect("it is current", (row.retained, row.fresh("ip") == row.ip), ("", True))

identity = ("pk", "first_seen", "since", "moved")
kept = Endpoint.objects.values_list(*identity).get(mac=CAM)
Endpoint.objects.filter(mac=CAM).update(source="", basis="", observed=None, collected=None)
expect("a row from before the upgrade is read", run(cam, pc, minutes=25), counts(changed=1))
row.refresh_from_db()
expect("completed", (row.source, row.observed, row.collected), ("netdisco", at(0), at(25)))
expect("not replaced", Endpoint.objects.values_list(*identity).get(mac=CAM), kept)
cache.set(jobs.READ, True, 600)  # as after a successful read by the job

user = get_user_model().objects.create_superuser("check", password=None)
client = Client(headers={"host": "localhost"})
client.force_login(user)


def page(url):
    response = client.get(url)
    expect(f"GET {url}", response.status_code, 200)
    return b"".join(response.streaming_content if response.streaming else [response.content]).decode()


for text in ("00:40:8c:00:00:01", "00-40-8C-00-00-01", "0040.8c00.0001", "00408C000001"):
    body = page(f"/search/?q={text}")
    expect(f"search {text} shows switch and port", ("sw1" in body, "Gi1" in body), (True, True))

one, api_one = f"/plugins/netops/endpoints/{row.pk}/", f"/api/plugins/netops/endpoints/{row.pk}/"
expect("the basis is on the page", endpoints.DIRECT in page(one), True)
expect("the API says it is confirmed", '"confirmed":true' in page(api_one), True)
cache.delete(jobs.READ)  # nothing has read the source lately, e.g. no worker runs
expect(
    "an old status is not shown as current",
    (row.status, row.get_status_display(), row.get_status_color()),
    ("active", "Not confirmed", "orange"),
)
expect("on the endpoint's page", "Not confirmed" in page(one), True)
expect("nor by the API", '"confirmed":false' in page(api_one), True)
cache.set(jobs.READ, True, 600)

expect("moved", run(seen(CAM, "sw2", "Gi1"), pc, minutes=30), counts(moved=1))
change = ObjectChange.objects.filter(
    changed_object_id=row.pk, changed_object_type__model="endpoint"
).get()
expect(
    "change log has old and new port",
    [(d["switch"], d["port"]) for d in (change.prechange_data, change.postchange_data)],
    [("sw1", "Gi1"), ("sw2", "Gi1")],
)
expect("search follows the move", "sw2" in page("/search/?q=0040.8c00.0001"), True)

expect(
    "a switch that does not answer: nobody says missing or active",
    run(pc, minutes=45, polled=["sw1"]),
    counts(changed=1, stale=1),
)
expect("on the page", "Switch not answering" in page("/plugins/netops/endpoints/?status=stale"), True)
expect("the same again writes nothing", run(pc, minutes=46, polled=["sw1"]), counts())
twice = (seen(CAM, "sw2", "Gi1", 47), seen(CAM, "sw1", "Gi2", 48), pc)
# The second change is the PC, whose switch answers again.
expect("on two ports at once: no move is made up", run(*twice, minutes=48), counts(changed=2))
row.refresh_from_db()
expect("and no certainty either", (row.status, row.switch, row.port), ("conflict", "sw2", "Gi1"))
expect(
    "the time of the port that is shown, not of the newer claim",
    (row.observed, row.basis),
    (at(47), "also claimed by sw1 Gi2"),
)
expect(
    "on the page", "Conflicting sightings" in page("/plugins/netops/endpoints/?status=conflict"), True
)
expect("the same conflict writes nothing", run(*twice, minutes=49), counts())
unconfirmed()
row.refresh_from_db()
expect("a source that stays unreadable confirms nothing", (row.status, row.port), ("stale", "Gi1"))
expect("and says why, keeping its time", (row.basis, row.observed), (endpoints.UNREADABLE, at(47)))


def says(mac, category="", **more):
    return {"mac": mac, "category": category, "maker": "", "product": "", "access": ""} | more


OTHER = "00:50:56:00:00:99"
phone = says(PC, "Phone", maker="M" * 200, product="P1", access="Known")
expect(
    "a type is stored for a known MAC only",
    identify([phone, says(OTHER, "Printer")]),
    {"found": 1, "changed": 1},
)
expect("no endpoint is made up", Endpoint.objects.filter(mac=OTHER).exists(), False)
expect("the same again writes nothing", identify([phone]), {"found": 1, "changed": 0})
expect("an empty value keeps the last one", identify([says(PC)]), {"found": 1, "changed": 1})
found = Endpoint.objects.get(mac=PC)
expect("type, and a maker cut to fit", (found.category, found.maker), ("Phone", "M" * 64))
expect("marked as not said any more", found.shown_category, "Phone (age not recorded)")
expect(
    "Netdisco's part is untouched", (found.switch, found.port, found.hostname), ("sw2", "Gi2", "pc-2")
)
expect(
    "the type can be filtered", PC.upper() in page("/plugins/netops/endpoints/?category=Phone"), True
)
expect("the type is on the page", "Phone" in page(f"/plugins/netops/endpoints/{found.pk}/"), True)
expect("a recognized camera counts as one", identify([says(PC, "Camera")])["changed"], 1)
both = (seen(CAM, "sw2", "Gi1"), seen(PC, "sw1", "Gi2"))
expect("and stays one when Netdisco sees it move", run(*both, minutes=50), counts(moved=1, changed=1))
found.refresh_from_db()
expect("in the camera list", (found.kind, found.port), ("camera", "Gi2"))
row.refresh_from_db()
expect("read again, both are current", (row.status, found.status), ("active", "active"))
run(seen(CAM, "sw2", "Gi1"), pc, minutes=52)
identify([phone])
expect("and no longer, when the type changes", Endpoint.objects.get(mac=PC).kind, "other")
Endpoint.objects.filter(mac=PC).update(moved=None)  # so that only the camera has moved from here on

expect("unplugged", run(pc, minutes=60), counts(missing=1))
row.refresh_from_db()
expect("missing keeps its last port", (row.status, row.switch, row.port), ("missing", "sw2", "Gi1"))
expect("and when it was last seen there", (row.basis, row.observed), (endpoints.GONE, at(0)))
expect("still missing writes nothing", run(pc, minutes=75), counts())
expect(
    "plugged back in",
    run(seen(CAM, "sw2", "Gi1"), pc, seen(NEW, "sw9", "Gi5"), minutes=90),
    counts(new=1, changed=1),
)
expect(
    "unknown switch is still shown",
    (Endpoint.objects.get(mac=NEW).device, Endpoint.objects.get(mac=NEW).switch),
    (None, "sw9"),
)
device("sw9", ["Gi5"])
expect(
    "linked once NetBox has the switch",
    run(seen(CAM, "sw2", "Gi1"), pc, seen(NEW, "sw9", "Gi5"), minutes=95),
    counts(changed=1),
)

listing = "/plugins/netops/endpoints/"
expect("list shows all", all(m.upper() in page(listing) for m in (CAM, PC, NEW)), True)
stamp = (start + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
expect("cameras only", [m.upper() in page(f"{listing}?kind=camera") for m in (CAM, PC)], [True, False])
expect(
    "moved filter",
    [m.upper() in page(f"{listing}?moved_after={stamp}") for m in (CAM, PC)],
    [True, False],
)
expect(
    "new filter", [m.upper() in page(f"{listing}?new_after={stamp}") for m in (NEW, PC)], [True, False]
)
page(f"{listing}{row.pk}/")
page(f"{listing}{row.pk}/changelog/")
expect("switch tab", CAM.upper() in page(f"/dcim/devices/{sw2.pk}/endpoints/"), True)
expect(
    "port tab",
    CAM.upper() in page(f"/dcim/interfaces/{sw2.interfaces.get(name='Gi1').pk}/endpoints/"),
    True,
)
page(f"{listing}?export=table")
expect(
    "API finds a MAC in Cisco notation",
    '"switch":"sw2"' in page("/api/plugins/netops/endpoints/?mac=0040.8c00.0001"),
    True,
)
expect(
    "API is read-only",
    client.post("/api/plugins/netops/endpoints/", {}, content_type="application/json").status_code,
    405,
)
expect(
    "branches do not copy endpoints", Endpoint._meta.db_table in str(get_tables_to_replicate()), False
)
sw2.delete()
row.refresh_from_db()
expect("deleting a switch keeps the endpoint", (row.device, row.switch), (None, "sw2"))
sw9 = Device.objects.get(name="sw9")
sw9.name = "sw9-new"
sw9.save()
everyone = (seen(CAM, "sw2", "Gi1"), pc, seen(NEW, "sw9-new", "Gi5"))
expect("renaming a switch is not a move", run(*everyone, minutes=100), counts(changed=1))
expect("renamed switch shows its new name", Endpoint.objects.get(mac=NEW).switch, "sw9-new")
expect("all unplugged", run(minutes=110, polled=["sw1", "sw2", "sw9-new"]), counts(missing=3))
expect("kept for 90 days", run(minutes=110 + 89 * 1440), counts())
expect("an absent switch cannot confirm expiry", run(minutes=110 + 91 * 1440, polled=[]), counts())
expect(
    "then forgotten",
    run(minutes=110 + 91 * 1440, polled=["sw1", "sw2", "sw9-new"]),
    counts(forgotten=2),
)
expect("except the known camera", [e.asset for e in Endpoint.objects.all()], [camera])

# The background job end to end, with the connector's database replaced by its sample.
import json  # noqa: E402
import os  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402
from uuid import uuid4  # noqa: E402

import psycopg  # noqa: E402
from core.models import Job  # noqa: E402
from ipam.models import IPAddress  # noqa: E402
from netbox.registry import registry  # noqa: E402

from connectors.netdisco import connector  # noqa: E402

Endpoint.objects.all().delete()
access = device("access-01", ["GigabitEthernet1/0/3"])
port = access.interfaces.get()
access.primary_ip4 = IPAddress.objects.create(address="192.0.2.1/32", assigned_object=port)
access.save()
rows = json.loads(Path(connector.__file__).with_name("sample.json").read_text())
topology = {
    "uplinks": {("192.0.2.1", "GigabitEthernet1/0/4")},
    "doubtful": set(),
    "own": set(),
    "switches": {
        "192.0.2.1": {"name": "x", "fresh": True},
        "192.0.2.8": {"name": "access-02.example.net", "fresh": True},
    },
}
with (
    patch.object(connector, "read", return_value=(rows, [])),
    patch.object(connector, "topology", return_value=topology),
):
    expect("job stores what Netdisco knows", jobs.run(), counts(new=2))
    with CaptureQueriesContext(connection) as queries:
        expect("a second run changes nothing", jobs.run(), counts())
    expect("and writes nothing", writes(queries), [])
sampled = Endpoint.objects.get(mac=CAM)
expect(
    "the switch's time is shown, not the job's",
    (sampled.source, sampled.observed, sampled.collected > sampled.observed),
    ("netdisco", datetime(2026, 1, 1, 12, tzinfo=UTC), True),
)
expect(
    "NetBox's name wins, Netdisco's is the fallback, uplinks are skipped",
    sorted(Endpoint.objects.values_list("switch", "port", "hostname")),
    [
        ("access-01", "GigabitEthernet1/0/3", "dock-camera.example.net"),
        ("access-02", "GigabitEthernet1/0/9", ""),
    ],
)
topology["switches"].pop("192.0.2.8")
with (
    patch.object(connector, "read", return_value=(rows[:1], [])),
    patch.object(connector, "topology", return_value=topology),
):
    expect("a switch absent from Netdisco was not polled", jobs.run(), counts(stale=1))


def statuses():
    return sorted(Endpoint.objects.values_list("status", flat=True))


def unreadable(error=psycopg.OperationalError):
    """The statuses after a run that could not read Netdisco's database."""
    with patch.object(connector, "read", side_effect=error):
        try:
            jobs.run()
        except error:
            return statuses()
    raise SystemExit("FAIL the job hid that Netdisco could not be read")


expect("a short Netdisco outage changes nothing", unreadable(), ["active", "stale"])
cache.delete(jobs.READ)
expect("a long one leaves nothing current", unreadable(), ["stale", "stale"])
expect(
    "switches without a name stay apart",
    jobs.switch_names({"198.51.100.1": {"name": None}, "198.51.100.2": {"name": ""}}),
    {"198.51.100.1": "198.51.100.1", "198.51.100.2": "198.51.100.2"},
)
expect(
    "NetBox runs it on a schedule",
    registry["system_jobs"][jobs.EndpointSync],
    {"interval": jobs.MINUTES},
)


def read_netdisco(rows, around):
    """One run on these answers of Netdisco: what it changed, and how many warnings it gave."""
    warned = []
    with (
        patch.object(connector, "read", return_value=(rows, [])),
        patch.object(connector, "topology", return_value=around),
    ):
        return jobs.run(warned.append), len(warned)


topology["switches"]["192.0.2.8"] = {"name": "access-02.example.net", "fresh": True}
read_netdisco(rows, topology)
expect("read again, both are current", statuses(), ["active", "active"])
cache.delete(jobs.READ)
expect("a failure that is not the database's counts too", unreadable(ValueError), ["stale", "stale"])

read_netdisco(rows, topology)
with patch.dict(os.environ):
    os.environ.pop("NETDISCO_DSN", None)
    job = Job.objects.create(name=jobs.EndpointSync.name, job_id=uuid4())
    jobs.EndpointSync.handle(job)
job.refresh_from_db()
expect("without its DSN nothing stays current", statuses(), ["stale", "stale"])
expect(
    "for that reason",
    set(Endpoint.objects.values_list("basis", flat=True)),
    {endpoints.UNCONFIGURED},
)
expect(
    "and the job says so",
    "2 endpoints are no longer shown as current" in str(job.log_entries),
    True,
)

# Switches that share a short name, as in two sites with their own DNS zones.
expect(
    "the one NetBox knows by address keeps its name, the other is not merged into it",
    jobs.switch_names(
        {"192.0.2.1": {"name": "x"}, "192.0.2.8": {"name": "access-01.annex.example.net"}}
    ),
    {"192.0.2.1": "access-01", "192.0.2.8": "192.0.2.8"},
)
expect(
    "nor are two that NetBox does not know",
    jobs.switch_names(
        {"198.51.100.1": {"name": "core.a.example"}, "198.51.100.2": {"name": "core.b.example"}}
    ),
    {"198.51.100.1": "198.51.100.1", "198.51.100.2": "198.51.100.2"},
)
twin = Device.objects.create(
    name="access-01",
    site=Site.objects.create(name="Annex", slug="annex"),
    role=role,
    device_type=kind,
)
expect(
    "a name NetBox has twice links to neither device",
    jobs.switch_names({"192.0.2.1": {"name": "x"}}),
    {"192.0.2.1": "192.0.2.1"},
)
twin.delete()
Endpoint.objects.all().delete()
topology["switches"]["192.0.2.8"] = {"name": "access-01.annex.example.net", "fresh": False}
read_netdisco(rows, topology)
expect(
    "a silent switch does not borrow its namesake's answer",
    sorted(Endpoint.objects.values_list("switch", "status")),
    [("192.0.2.8", "stale"), ("access-01", "active")],
)

# A switch that answers with only part of its MAC table.
Endpoint.objects.all().delete()
wall = [
    rows[2]
    | {
        "node.switch": "192.0.2.1",
        "node.mac": f"02:00:00:00:10:{n:02x}",
        "node.port": f"GigabitEthernet1/0/{n + 10}",
    }
    for n in range(12)
]
around = topology | {
    "uplinks": set(),
    "switches": {
        "192.0.2.1": {"name": "x", "fresh": True},
        "192.0.2.8": {"name": "access-02.example.net", "fresh": True},
    },
}
expect("twelve devices on one switch", read_netdisco(wall, around), (counts(new=12), 0))
expect(
    "most gone at once: none is called missing or active",
    read_netdisco(wall[:5], around),
    (counts(changed=5, stale=7), 1),
)
expect(
    "all of them for the partial reading",
    set(Endpoint.objects.values_list("basis", flat=True)),
    {endpoints.PARTIAL},
)
expect("the same again warns and writes nothing", read_netdisco(wall[:5], around), (counts(), 1))
cache.set(jobs.HELD, dict.fromkeys(cache.get(jobs.HELD), 0.0), None)  # as if a day had passed
expect(
    "a reading that stays so is believed",
    read_netdisco(wall[:5], around),
    (counts(changed=5, missing=7), 0),
)
expect("all seen again", read_netdisco(wall, around), (counts(changed=7), 0))
expect("half of them going is ordinary", read_netdisco(wall[:6], around), (counts(missing=6), 0))
read_netdisco(wall, around)
repatched = wall[:5] + [row | {"node.switch": "192.0.2.8"} for row in wall[5:]]
expect(
    "most of them moving to another switch is not a partial reading",
    read_netdisco(repatched, around),
    (counts(moved=7), 0),
)

# What ClearPass sent by syslog, as the receiver leaves it, at the size of a large network.
import tempfile  # noqa: E402
from time import perf_counter  # noqa: E402

from lab.clearpass import message  # noqa: E402

with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"NETOPS_SYSLOG": folder}):
    expect("without ClearPass there is nothing to do", jobs.types(), None)
    spool = Path(folder, "clearpass")
    spool.write_text(message("00408c000001", "Network Camera", "Axis Network Camera") + "\n")
    Endpoint.objects.all().delete()
    run(cam, pc)
    cache.set(jobs.READ, True, 600)

    def filed(arrived, category="Network Camera", mac="00408c000001"):
        """A message as the receiver files it: the time of receipt first."""
        return f"{arrived.isoformat()} {message(mac, category, 'Axis Network Camera')}\n"

    def typed():
        return Endpoint.objects.get(mac=CAM)

    arrived = timezone.now().replace(microsecond=0) - timedelta(minutes=5)
    spool.write_text(filed(arrived))
    expect("the job adds what ClearPass said", jobs.types(), ({"found": 1, "changed": 1}, []))
    got = typed()
    expect(
        "with its source, both times and state",
        (got.nac_source, got.nac_collected, got.nac_reported, got.nac_state),
        ("clearpass", arrived, "Dec 23 2026 14:56:52", "current"),
    )
    with CaptureQueriesContext(connection) as queries:
        expect("the same files again", jobs.types(), ({"found": 1, "changed": 0}, []))
    expect("write nothing", writes(queries), [])
    updated = typed().last_updated
    spool.write_text(filed(arrived + timedelta(minutes=1)))
    expect("said again later is no change", jobs.types(), ({"found": 1, "changed": 0}, []))
    got = typed()
    expect(
        "only the time of receipt moves",
        (got.nac_collected, got.last_updated, history(got)),
        (arrived + timedelta(minutes=1), updated, 0),
    )
    spool.write_text(filed(arrived) + filed(arrived + timedelta(minutes=2), category=""))
    expect("a later message without the type", jobs.types(), ({"found": 1, "changed": 1}, []))
    expect("keeps it, marked", typed().shown_category, "Camera (earlier message)")
    spool.write_text(filed(arrived - timedelta(days=2)))
    jobs.types()
    expect("ClearPass stopped: nothing is current", typed().shown_category, "Camera (stale)")
    expect("on the page", "Camera (stale)" in page(f"{listing}{typed().pk}/"), True)
    expect("in the list", "Camera (stale)" in page(listing), True)
    spool.write_text(filed(arrived))
    jobs.types()
    expect("heard again", typed().nac_state, "current")
    spool.write_text(filed(arrived, mac="005056000002", category="Computer"))
    expect("ClearPass no longer has the camera", jobs.types(), ({"found": 1, "changed": 2}, []))
    expect("it is stale", (typed().category, typed().nac_state), ("Camera", "stale"))
    spool.unlink()
    expect("ClearPass data gone altogether", jobs.types(), ({"found": 0, "changed": 1}, []))
    expect(
        "everything it said is stale",
        sorted(e.nac_state for e in Endpoint.objects.all()),
        ["stale", "stale"],
    )
    expect("and marked only once", jobs.types(), None)
    spool.write_text(message("00408c000001", "Network Camera", "Axis Network Camera") + "\n")
    jobs.types()
    got = typed()
    expect("no receipt time is made up", (got.nac_collected, got.nac_state), (None, "unrecorded"))
    Endpoint.objects.all().delete()
    size = 50_000
    macs = [f"{0x020000000000 + n:012x}" for n in range(size)]
    run(*(seen(endpoints.normalize(mac), "sw1", f"P{n % 48}") for n, mac in enumerate(macs)))
    text = "".join(f"{arrived.isoformat()} {message(mac, 'Computer', 'Windows 11')}\n" for mac in macs)
    spool.write_text(text)
    Path(folder, "clearpass.2026-12-23-1").write_text(text)
    for label, changed in (("first", size), ("unchanged", 0)):
        start_clock = perf_counter()
        expect(f"{label} run", jobs.types(), ({"found": size, "changed": changed}, []))
        print(
            f"TIME {label} run, 100,000 messages for {size} endpoints: {perf_counter() - start_clock:.1f} s"
        )
print("JOB PASSED")
