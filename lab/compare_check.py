"""Compare with the network, inside a throwaway NetBox: `manage.py shell < lab/compare_check.py`. Never on one in use."""

import os
from types import SimpleNamespace
from unittest.mock import patch

from dcim.models import Cable, Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.contrib.auth import get_user_model
from extras.models import ScriptModule
from ipam.models import IPAddress
from netops_netbox import compare, device_list

from connectors.netdisco import connector

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label)


site = Site.objects.create(name="Harbor", slug="harbor")
role = DeviceRole.objects.create(name="Access", slug="access")
kind = DeviceType.objects.create(
    manufacturer=Manufacturer.objects.create(name="C", slug="c"), model="S", slug="s"
)
ios = Platform.objects.create(name="ios", slug="ios")


def switch(number, ports, serial):
    item = Device.objects.create(
        name=f"sw{number}", site=site, role=role, device_type=kind, platform=ios, serial=serial
    )
    made = [Interface.objects.create(device=item, name=name, type="1000base-t") for name in ports]
    item.primary_ip4 = IPAddress.objects.create(address=f"192.0.2.{number}/32", assigned_object=made[0])
    item.save()
    return item, made


one, (_, a1, a2, a3) = switch(
    1, ["Vlan1", "GigabitEthernet1/0/1", "GigabitEthernet1/0/2", "GigabitEthernet1/0/3"], "A"
)
two, (_, b1, b2, b3) = switch(
    2, ["Vlan1", "GigabitEthernet1/0/1", "GigabitEthernet1/0/2", "GigabitEthernet1/0/3"], ""
)
switch(3, ["Vlan1"], "C")
Cable(a_terminations=[a2], b_terminations=[b3]).save()


def link(here, port, there, other, name=""):
    return {
        "address": f"192.0.2.{here}",
        "port": port,
        "remote": there,
        "remote_port": other,
        "remote_name": name,
    }


found = {
    "devices": [
        {
            "address": "192.0.2.1",
            "name": "sw1",
            "serial": "A",
            "up": ["GigabitEthernet1/0/1", "GigabitEthernet1/1/4"],
            "fresh": True,
        },
        {"address": "192.0.2.2", "name": "sw2", "serial": "B", "up": None, "fresh": True},
        {"address": "192.0.2.9", "name": "old", "serial": "", "up": []},
    ],
    "links": [
        link(
            1, "GigabitEthernet1/0/1", "10.0.0.2", "Gi1/0/1"
        ),  # sw2 announces another of its addresses
        link(2, "GigabitEthernet1/0/1", "192.0.2.1", "GigabitEthernet1/0/1"),
        link(1, "GigabitEthernet1/0/2", "192.0.2.2", "Gi1/0/2"),
        link(1, "GigabitEthernet1/0/3", "198.51.100.7", "eth0", "firewall"),
    ],
    "aliases": {"10.0.0.2": "192.0.2.2", "192.0.2.2": "192.0.2.2", "192.0.2.1": "192.0.2.1"},
}


def suggested(links=found["links"], devices=found["devices"]):
    with patch.object(connector, "discovered", lambda: found | {"links": links, "devices": devices}):
        return [(x.pk, y.pk) for x, y in compare.run()[1]]


one_end, other_end = found["links"][:2]
expect("one end's report is not enough", suggested([one_end]), [])
expect(
    "a contradictory serial disqualifies the pair",
    suggested(devices=[found["devices"][0] | {"serial": "replaced"}, found["devices"][1]]),
    [],
)
expect(
    "an old read suggests nothing",
    suggested(devices=[found["devices"][0], found["devices"][1] | {"fresh": False}]),
    [],
)
expect(
    "a second report of one port suggests nothing",
    suggested([one_end, other_end, link(3, "Vlan1", "192.0.2.2", "GigabitEthernet1/0/1")]),
    [],
)
expect(
    "a port name NetBox cannot place suggests nothing",
    suggested([one_end | {"remote_port": "aabb.ccdd.eeff"}, other_end]),
    [],
)

with patch.object(connector, "discovered", lambda: found), patch.object(connector, "bridges", list):
    notes, cables = compare.run()
    expect(
        "only the undocumented link both ends report",
        [(x.pk, y.pk) for x, y in cables],
        [(a1.pk, b1.pk)],
    )
    said = {str(device): sorted(lines) for device, lines in notes.items()}
    expect(
        "sw1",
        said["sw1"],
        [
            "GigabitEthernet1/0/2: the documented cable leads to sw2 GigabitEthernet1/0/3, the device says sw2 GigabitEthernet1/0/2 (only sw1 reports this link)",
            "GigabitEthernet1/0/3 leads to `firewall`, which is not in NetBox",
            "ports in use that NetBox lacks: GigabitEthernet1/1/4",
        ],
    )
    expect(
        "sw2",
        said["sw2"],
        [
            "GigabitEthernet1/0/2: no cable is documented, the device says sw1 GigabitEthernet1/0/2 (only sw1 reports this link)",
            "serial number: NetBox (none), the device says `B`",
        ],
    )
    expect("sw3", said["sw3"], ["Netdisco has never read it"])
    expect("unknown", said["None"], ["`old` (192.0.2.9) is read by Netdisco but is not in NetBox"])
    script = ScriptModule.objects.get(file_path="netops.py").module_scripts["CompareNetwork"]()
    script.request = SimpleNamespace(
        user=get_user_model().objects.create_superuser("reviewer", password=None)
    )
    expect("without Netdisco it says so", script.run({"cables": False}, False), "")
    os.environ["NETDISCO_DSN"] = "stand-in"  # the form asks only whether there is one
    preview = script.run({"cables": False}, False)
    expect("the preview names the pair", "sw1 GigabitEthernet1/0/1" in preview, True)
    script.run({"cables": True, "reviewed": compare.digest([(a1, b2)])}, True)
    expect("a different pair is not approved", Cable.objects.count(), 1)
    script.run({"cables": True, "reviewed": preview.split()[-1]}, True)
    a1.refresh_from_db()
    expect("the cable says where it came from", a1.cable.description, compare.ORIGIN)
    expect("nothing more to suggest", compare.run()[1], [])
    expect("one device only", list(compare.run(two)[0]), [two])
links = [
    {
        "ends": (("192.0.2.1", "Gi1"), ("192.0.2.2", "Gi2")),
        "names": ("AP1", "AP2"),
        "seen": (3, 1),
        "sure": True,
    },
    {
        "ends": (("192.0.2.2", "Gi3"), ("192.0.2.77", "Gi4")),
        "names": ("AP3", "AP4"),
        "seen": (1, 1),
        "sure": False,
    },
]
with patch.object(connector, "bridges", lambda: links):
    expect("a wireless bridge", compare.wireless(one), [(one, "sw1 Gi1 - `AP1` ~ `AP2` - Gi2 sw2")])
    expect("a doubtful one says so", "check on site" in compare.wireless()[1][1], True)
expect("a push now knows the uplinks", device_list.uplinks([one.pk])[one.pk], {a1.name, a2.name})
print("COMPARE PASSED")
