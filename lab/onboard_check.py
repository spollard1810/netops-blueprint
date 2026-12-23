"""The SolarWinds import against NetBox's real API, inside a throwaway NetBox. Never on a database in use.

    manage.py shell < lab/onboard_check.py      PYTHONPATH: apps/automation; REPO: this repository's root

Refuses to run when NetBox already holds devices. SolarWinds is the simulator's data, no server is contacted.
"""

import os
from ipaddress import ip_network
from pathlib import Path

from core.models import ObjectType
from dcim.models import Device, DeviceType, Location, Region, Site
from django.contrib.auth import get_user_model
from extras.models import CustomField
from rest_framework.test import APIClient

from connectors.solarwinds import connector
from netops.netbox import NetBox
from netops.onboarding import Import
from netops_inventory import onboard

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")

for name in ("orion_key", "orion_ip", "orion_model"):
    field, _ = CustomField.objects.get_or_create(name=name, defaults={"type": "text"})
    field.object_types.set([ObjectType.objects.get(app_label="dcim", model="device")])
client = APIClient(headers={"host": "localhost"})
client.force_authenticate(get_user_model().objects.create_superuser("onboard-check", password=None))
writes = []


class Api(NetBox):
    """netops.netbox.NetBox with NetBox called in-process instead of over HTTPS."""

    def __init__(self, apply):
        self.apply, self.actions, self.cache, self.loaded_types = apply, [], {}, set()

    def api(self, method, path, params=None, json=None):
        if method == "GET":
            response = client.get(f"/api/{path}/", params)
        else:
            writes.append((method, path))
            response = getattr(client, method.lower())(f"/api/{path}/", json, format="json")
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"NetBox {method} {path}: HTTP {response.status_code} {response.data}")
        return response.json()


def node(number, model="Catalyst 9300-24T", **values):
    row = {
        "NodeID": number,
        "IPAddress": f"192.0.2.{number}",
        "SysName": f"sw-{number}",
        "MachineType": model,
    }
    return row | {f"custom.{name}": value for name, value in values.items()}


def run(*rows, apply=True, move=True):
    writes.clear()
    records = connector.records(rows, connector.load_mapping("/nonexistent"))
    placed = onboard.place(records, [ip_network("192.0.2.0/24")])
    return Import(Api(apply), "solarwinds", Path(os.environ["REPO"], "catalog"), move=move).run(placed)


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label)


harbor = {"Region": "West", "Site": "Harbor", "Building": "Building 2", "Floor": "3"}
one, two = node(1, **harbor), node(2, "Catalyst 9400-UNKNOWN", Site="Harbor")
server = node(3, "Windows 2022 Server", Site="Datacenter")

report = run(one, two, server, apply=False)
expect("a check writes nothing", (writes, Device.objects.count(), Site.objects.count()), ([], 0, 0))
expect("a check reports what would be created", report["created"]["devices"], 2)

report = run(one, two, server)
sw1 = Device.objects.get(name="sw-1")
expect(
    "device is placed in region, site and nested location",
    (sw1.site.region.name, sw1.site.name, sw1.location.name, sw1.location.parent.name),
    ("West", "Harbor", "3", "Building 2"),
)
expect("management address", str(sw1.primary_ip4.address), "192.0.2.1/32")
expect("exact catalog model brings its ports", sw1.interfaces.count() > 24, True)
sw2 = Device.objects.get(name="sw-2")
expect("unknown variant keeps the source's text", sw2.device_type.model, "Catalyst 9400-UNKNOWN")
expect(
    "held back with a reason",
    report["held_back"],
    [{"id": "3", "name": "sw-3", "reasons": ["unsupported model: Windows 2022 Server"]}],
)
expect("a held-back node creates no site", Site.objects.filter(slug="datacenter").exists(), False)

report = run(one, two, server)
expect("a second run writes nothing", (writes, report["created"]), ([], {}))

report = run(one | {"custom.Floor": "4"}, two, server)
sw1.refresh_from_db()
expect(
    "a new floor in the source moves the device", (sw1.location.name, len(report["moved"])), ("4", 1)
)
pier = one | {"custom.Site": "Pier", "custom.Building": None, "custom.Floor": None}
report = run(pier, two, server, move=False)
sw1.refresh_from_db()
expect(
    "site_owner netbox only reports",
    (sw1.site.name, report["differences"][0]["what"]),
    ("Harbor", "site"),
)
report = run(one | {"custom.Site": None, "custom.Floor": None, "custom.Building": None}, two, server)
sw1.refresh_from_db()
expect(
    "a site the source lost does not unplace the device",
    (sw1.site.name, report["moved"]),
    ("Harbor", []),
)

report = run(two, server)
expect(
    "gone from the source: reported, kept",
    (report["not_in_source"], Device.objects.count()),
    (["sw-1"], 2),
)

# Devices NetBox had before.
site = Site.objects.get(slug="harbor")
old = Device.objects.create(name="sw-4", site=site, role=sw1.role, device_type=sw1.device_type)
report = run(one, two, server, node(4, Site="Pier"))
old.refresh_from_db()
expect(
    "same name is linked, not duplicated",
    (report["linked"], old.cf["orion_key"]),
    (["sw-4"], "solarwinds:4"),
)
expect("and gets the platform it lacked", old.platform.slug, "ios")
expect("and gets its management address", str(old.primary_ip4.address), "192.0.2.4/32")
report = run(
    one,
    two,
    server,
    node(4, Site="Harbor"),
    node(9) | {"IPAddress": "192.0.2.4"},
    node(5) | {"SysName": "sw-2"},
)
reasons = {row["id"]: row["reasons"] for row in report["held_back"]}
expect("two nodes with one address", reasons["9"], ["address used by several devices"])
expect("two nodes with one name", reasons["5"], ["name used by several devices"])
Device.objects.filter(name="sw-2").update(custom_field_data={})
report = run(one, server, node(7) | {"SysName": "sw-2"})
expect(
    "name in NetBox with another address",
    report["held_back"][-1]["reasons"],
    ["NetBox device with this name has address 192.0.2.2"],
)
report = run(one, server, node(2) | {"SysName": "other"})
expect(
    "address in NetBox under another name",
    report["held_back"][-1]["reasons"],
    ["address belongs to NetBox device sw-2"],
)

# A run that stops half way is finished by the next one.
api = Api.api


def failing(self, method, path, **values):
    if method == "POST" and path == "ipam/ip-addresses":
        raise RuntimeError("NetBox unavailable")
    return api(self, method, path, **values)


Api.api = failing
report = run(one, server, node(8, **harbor))
expect("a failed device is reported", report["held_back"][-1]["reasons"], ["NetBox unavailable"])
Api.api = api
report = run(one, server, node(8, **harbor))
expect(
    "and finished by the next run",
    str(Device.objects.get(name="sw-8").primary_ip4.address),
    "192.0.2.8/32",
)
expect(
    "no duplicates",
    (
        Region.objects.count(),
        Location.objects.filter(site=site).count(),
        DeviceType.objects.filter(manufacturer__slug="cisco").count(),
    ),
    (1, 3, 2),
)

# What the import created becomes the device list for the other services.
import json  # noqa: E402
import tempfile  # noqa: E402

from netops_netbox import device_list  # noqa: E402

from netops_inventory.model import inventory  # noqa: E402

folder = Path(tempfile.mkdtemp())
device_list.FILE, device_list.SETTINGS = folder / "devices.yml", folder / "onboarding.yml"
device_list.SETTINGS.write_text("management_networks: [192.0.2.0/29]\n")
Device.objects.filter(name="sw-2").update(status="offline")
count, left_out, changed = device_list.write()
listed = {d.name: d for d in inventory(device_list.FILE)}
expect(
    "active devices inside the networks are listed", (sorted(listed), changed), (["sw-1", "sw-4"], True)
)
expect(
    "with what the jobs need",
    (listed["sw-1"].address, listed["sw-1"].platform, listed["sw-1"].source_id),
    ("192.0.2.1", "ios", "1"),
)
expect(
    "the others have a reason",
    left_out,
    {"sw-2": "status is offline", "sw-8": "primary IP outside management_networks"},
)
expect("an unchanged list is not rewritten", device_list.write()[2], False)
from dcim.models import Cable, Interface  # noqa: E402

near = Interface.objects.filter(device__name="sw-1", mgmt_only=False).order_by("name").first()
far = Interface.objects.create(device=old, name="Gi9", type="1000base-t")
Cable(a_terminations=[near], b_terminations=[far]).save()
device_list.write()
rows = {
    row["name"]: row["transit_ports"]
    for row in json.loads("".join(device_list.FILE.read_text().splitlines(True)[1:]))
}
expect("documented links between network devices are transit ports", rows["sw-1"], [near.name])
print("ALL PASSED")
