"""The ION import against NetBox's real API, inside a throwaway NetBox, from the simulated Prisma SD-WAN (lab/ion.py).

manage.py shell < lab/ion_check.py      PYTHONPATH: apps/automation and the repository; REPO: its root
"""

import os
from ipaddress import ip_network
from pathlib import Path

from circuits.models import Circuit, CircuitTermination
from dcim.models import Device
from ipam.models import IPAddress, Prefix

from connectors.ion import connector as ion
from lab.ion import ROUTER, simulator
from lab.netbox_api import Api, expect, prepare, writes
from netops.commands.onboarding import _details
from netops.onboarding import Import
from netops_inventory import onboard

prepare("ion_element")


def run(apply=True):
    writes.clear()
    fields = ion.load_mapping("/nonexistent")
    placed = onboard.place(ion.records(ion.read(fields)[0], fields), [ip_network("192.0.2.0/24")])
    nb = Api(apply)
    importer = Import(nb, "ion", Path(os.environ["REPO"], "catalog"), key="ion_element")
    report = importer.run(placed)
    return report | {"details": _details(nb, ion, importer, placed)}


with simulator() as (tenant, env):
    os.environ.update(env)
    report = run(apply=False)
    expect("a check writes nothing", (writes, Device.objects.count()), ([], 0))
    report = run()
    expect("nothing failed", (report["held_back"], report["details"]["notes"]), ([], []))
    expect(
        "only the spare has no details",
        report["details"]["not_read"],
        {"spare-ion": "not assigned to a site in Prisma SD-WAN"},
    )
    router = Device.objects.get(name="branch-ion-1")
    expect(
        "router",
        (router.site.name, router.platform.slug, router.cf["ion_element"], router.primary_ip4),
        ("Harbor", "ion", ROUTER, None),
    )
    expect("catalog model", router.device_type.model, "ION 3200")
    port = router.interfaces.get(name="Port 1")
    expect(
        "cloud port 1 is hardware Port 1",
        (port.description, [str(a.address) for a in port.ip_addresses.all()]),
        ("ISP A", ["203.0.113.6/29"]),
    )
    expect("a disabled port is disabled", router.interfaces.get(name="Port 4").enabled, False)
    expect(
        "sub-interface with its address",
        str(IPAddress.objects.get(assigned_object_id=router.interfaces.get(name="5.10").pk).address),
        "10.20.10.1/24",
    )
    prefix = Prefix.objects.get()
    expect(
        "LAN network",
        (str(prefix.prefix), prefix.description, prefix.scope),
        ("10.20.10.0/24", "Users", router.site),
    )
    circuit = Circuit.objects.get(cid="branch-ion-1 ISP A fiber")
    expect(
        "WAN link",
        (circuit.provider.name, circuit.type.name, circuit.commit_rate),
        ("ISP A", "Internet", 500000),
    )
    end = CircuitTermination.objects.get(circuit=circuit)
    expect("its site and upload speed", (end.termination, end.upstream_speed), (router.site, 50000))
    run()
    expect("a second run writes nothing", writes, [])
    tenant.interfaces[0]["description"] = "ISP A, new modem"
    tenant.wan[0]["link_bw_down"] = 1000
    run()
    port.refresh_from_db()
    circuit.refresh_from_db()
    expect(
        "changes follow the cloud",
        (port.description, circuit.commit_rate, len(writes)),
        ("ISP A, new modem", 1000000, 2),
    )
    tenant.interfaces[1]["ipv4_config"]["static_config"]["address"] = (
        "198.51.100.3/30"  # a broadcast address
    )
    tenant.lan.append({"id": "l2", "name": "Voice", "ipv4_config": {"prefixes": ["10.20.20.0/24"]}})
    report = run()
    expect("NetBox refuses one address", "broadcast" in report["details"]["notes"][0], True)
    expect("and still gets the rest", Prefix.objects.filter(description="Voice").count(), 1)
print("ALL PASSED")
