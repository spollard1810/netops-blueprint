"""Endpoint tracking inside a throwaway NetBox: `manage.py shell < lab/endpoints_check.py`. Never on a database in use.

Refuses to run when NetBox already holds devices.
"""

from datetime import timedelta

from core.models import ObjectChange
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from extras.models import CustomField
from netbox_branching.utilities import get_tables_to_replicate
from netops_netbox.models import Endpoint
from netops_netbox.sync import apply, identify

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


def run(*rows, minutes=0, polled=("sw1", "sw2")):
    return apply(rows, uplinks={("sw1", "Up1")}, polled=polled, now=start + timedelta(minutes=minutes))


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
writes = [q["sql"] for q in queries if q["sql"].split()[0] in ("INSERT", "UPDATE", "DELETE")]
expect("unchanged run writes nothing", writes, [])

user = get_user_model().objects.create_superuser("check", password=None)
client = Client(headers={"host": "localhost"})
client.force_login(user)


def page(url):
    response = client.get(url)
    expect(f"GET {url}", response.status_code, 200)
    return response.content.decode()


for text in ("00:40:8c:00:00:01", "00-40-8C-00-00-01", "0040.8c00.0001", "00408C000001"):
    body = page(f"/search/?q={text}")
    expect(f"search {text} shows switch and port", ("sw1" in body, "Gi1" in body), (True, True))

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
expect("an empty value keeps the last one", identify([says(PC)]), {"found": 1, "changed": 0})
found = Endpoint.objects.get(mac=PC)
expect("type, and a maker cut to fit", (found.category, found.maker), ("Phone", "M" * 64))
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
run(seen(CAM, "sw2", "Gi1"), pc, minutes=52)
identify([phone])
expect("and no longer, when the type changes", Endpoint.objects.get(mac=PC).kind, "other")
Endpoint.objects.filter(mac=PC).update(moved=None)  # so that only the camera has moved from here on

expect("unplugged", run(pc, minutes=60), counts(missing=1))
row.refresh_from_db()
expect("missing keeps its last port", (row.status, row.switch, row.port), ("missing", "sw2", "Gi1"))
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
expect("then forgotten", run(minutes=110 + 91 * 1440), counts(forgotten=2))
expect("except the known camera", [e.asset for e in Endpoint.objects.all()], [camera])
print("ALL PASSED")

# The background job end to end, with the connector's database replaced by its sample.
import json  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

from ipam.models import IPAddress  # noqa: E402
from netbox.registry import registry  # noqa: E402
from netops_netbox import jobs  # noqa: E402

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
    expect("a second run writes nothing", jobs.run(), counts())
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
    expect("a switch removed from Netdisco has nothing current", jobs.run(), counts(missing=1))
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

# What ClearPass sent by syslog, as the receiver leaves it, at the size of a large network.
import os  # noqa: E402
import tempfile  # noqa: E402
from time import perf_counter  # noqa: E402

from lab.clearpass import message  # noqa: E402

with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"NETOPS_SYSLOG": folder}):
    expect("without ClearPass there is nothing to do", jobs.types(), None)
    spool = Path(folder, "clearpass")
    spool.write_text(message("00408c000001", "Network Camera", "Axis Network Camera") + "\n")
    Endpoint.objects.all().delete()
    run(cam, pc)
    expect("the job adds what ClearPass said", jobs.types(), ({"found": 1, "changed": 1}, []))
    Endpoint.objects.all().delete()
    size = 50_000
    macs = [f"{0x020000000000 + n:012x}" for n in range(size)]
    run(*(seen(endpoints.normalize(mac), "sw1", f"P{n % 48}") for n, mac in enumerate(macs)))
    text = "".join(message(mac, "Computer", "Windows 11") + "\n" for mac in macs)
    spool.write_text(text)
    Path(folder, "clearpass.2026-12-23-1").write_text(text)
    for label, changed in (("first", size), ("unchanged", 0)):
        start_clock = perf_counter()
        expect(f"{label} run", jobs.types(), ({"found": size, "changed": changed}, []))
        print(
            f"TIME {label} run, 100,000 messages for {size} endpoints: {perf_counter() - start_clock:.1f} s"
        )
print("JOB PASSED")
