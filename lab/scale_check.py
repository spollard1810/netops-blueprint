"""How long NetBox's own jobs take with many switches: made-up ones, in an empty throwaway NetBox with the worker's limits.

    sh lab/netbox_checks.sh lab/scale_check.py                     500 switches
    SWITCHES=1300 sh lab/netbox_checks.sh lab/scale_check.py       1,300

25 switches per site, each with 48 ports, 4 uplinks and two devices on every port. Their configurations are what the standard in
standards/ renders, between lines it does not own; on every tenth somebody changed a port. No switch is contacted, so it says
nothing about how fast Netdisco and Oxidized read real ones (docs/scale.md).
"""

import os
import re
import sys
import tempfile
import time
import traceback
from datetime import timedelta
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from unittest.mock import patch

from core.models import DataFile, DataSource
from dcim.models import Cable, Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import call_command
from django.db import connections
from django.test import Client
from django.utils import timezone
from extras.models import ConfigContext, ConfigTemplate, Script, ScriptModule, Tag, TaggedItem
from ipam.models import VLAN, IPAddress
from netbox_branching.models import Branch
from netbox_config_diff.models import ConfigCompliance, PlatformSetting
from netops_netbox import (
    approval,
    compare,
    compliance,
    device_list,
    events,
    follow,
    jobs,
    sections,
    sync,
)
from netops_netbox.models import CURRENT, Endpoint, SwitchPorts

from lab.netbox_api import expect
from netops_inventory import descriptions

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")
SWITCHES, SITE, PORTS = int(os.getenv("SWITCHES") or 500), 25, 48
ROOT = Path(os.environ["REPO"])
VLANS = range(10, 130, 10)
FIRST = ip_address("10.100.0.0")  # of the devices
AROUND = """version 17.9
vtp mode transparent
archive
 path flash:netops-archive
 maximum 5
{}ip forward-protocol nd
line vty 0 15
 transport input ssh
end
"""


def took(what, start):
    """Print how long it took, and the most memory this process ever had."""
    used = int(re.search(r"VmHWM:\s+(\d+)", Path("/proc/self/status").read_text())[1]) // 1024
    print(f"TIME {SWITCHES} switches, {what}: {time.monotonic() - start:.1f} s, {used} MB", flush=True)


def alone(job, *argv):
    """In a process of its own, as NetBox's worker does it with every job: then the memory is what this one needs."""
    connections.close_all()
    if not (child := os.fork()):
        failed = 1
        try:
            job(*argv)
            failed = 0
        except BaseException:
            traceback.print_exc()
        sys.stdout.flush()
        os._exit(failed)
    if os.waitpid(child, 0)[1]:
        raise SystemExit(f"FAIL {job.__name__} {argv}")


def files(source, texts):
    now = timezone.now()
    DataFile.objects.bulk_create(
        [
            DataFile(
                source=source,
                path=path,
                data=text.encode(),
                size=len(text),
                hash=sha256(text.encode()).hexdigest(),
                last_updated=now,
            )
            for path, text in texts.items()
        ],
        batch_size=500,
    )


def prepare():
    """The standard, the switches as after their import and a merged baseline, and what Oxidized published."""
    # The standard as tools/standards.py attaches it.
    sources = {
        name: DataSource.objects.create(
            name=name, type="local", source_url="/nowhere", status="completed"
        )
        for name in ("Standards", "Observed state")
    }
    files(
        sources["Standards"],
        {
            path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in (ROOT / "standards").rglob("*.*")
        },
    )
    template = ConfigTemplate.objects.create(
        name="Configuration standard",
        data_source=sources["Standards"],
        data_file=DataFile.objects.get(path="standards/root.j2"),
    )
    template.sync(save=True)
    maker = Manufacturer.objects.create(name="Cisco", slug="cisco")
    ios = Platform.objects.create(name="ios", slug="ios", config_template=template)
    PlatformSetting.objects.create(platform=ios, driver="cisco_iosxe", command="show running-config")
    for name, path, weight in (
        ("global", "standards/contexts/global.yml", 1000),
        ("ios", "standards/platforms/ios.yml", 2000),
    ):
        context = ConfigContext.objects.create(
            name=name,
            weight=weight,
            data_source=sources["Standards"],
            data_file=DataFile.objects.get(path=path),
            data={},
        )
        context.sync(save=True)

    # The switches, as after their import and a merged baseline.
    sites = Site.objects.bulk_create(
        [Site(name=f"Site {n:03}", slug=f"site-{n:03}") for n in range(-(-SWITCHES // SITE))]
    )
    VLAN.objects.bulk_create(
        [VLAN(site=site, vid=vid, name=f"users-{vid}") for site in sites for vid in VLANS]
    )
    vlans = {(vlan.site_id, vlan.vid): vlan for vlan in VLAN.objects.all()}
    role = DeviceRole.objects.create(name="Access", slug="access")
    kind = DeviceType.objects.create(manufacturer=maker, model="C9300-48P", slug="c9300-48p")
    common = {"role": role, "device_type": kind, "platform": ios}
    switches = Device.objects.bulk_create(
        [Device(name=f"switch-{n:04}", site=sites[n // SITE], **common) for n in range(SWITCHES)]
    )
    ports = []
    for switch in switches:
        for n in range(1, PORTS + 1):
            vlan = vlans[switch.site_id, VLANS[n % len(VLANS)]]
            name, access = f"GigabitEthernet1/0/{n}", {"mode": "access", "untagged_vlan": vlan}
            ports.append(
                Interface(
                    device=switch, name=name, type="1000base-t", description=f"desk {n}", **access
                )
            )
        for n in range(1, 5):
            name = f"TenGigabitEthernet1/1/{n}"
            ports.append(Interface(device=switch, name=name, type="10gbase-x-sfpp", mode="tagged"))
    Interface.objects.bulk_create(ports, batch_size=5000)
    tagged = Interface.tagged_vlans.through
    tagged.objects.bulk_create(
        [
            tagged(interface_id=port.pk, vlan_id=vlans[port.device.site_id, vid].pk)
            for port in ports
            if port.mode == "tagged"
            for vid in VLANS
        ],
        batch_size=5000,
    )
    addresses = IPAddress.objects.bulk_create(
        [
            IPAddress(address=f"10.{n // 250}.{n % 250}.1/24", assigned_object=ports[n * (PORTS + 4)])
            for n in range(SWITCHES)
        ]
    )
    for switch, address in zip(switches, addresses, strict=True):
        switch.primary_ip4 = address
    Device.objects.bulk_update(switches, ["primary_ip4"], batch_size=500)
    managed = Tag.objects.create(name=sections.MANAGED, slug=sections.MANAGED)
    kind_of_device = ContentType.objects.get_for_model(Device)
    TaggedItem.objects.bulk_create(
        [
            TaggedItem(content_type=kind_of_device, object_id=switch.pk, tag=managed)
            for switch in switches
        ]
    )
    by_name = {(port.device_id, port.name): port for port in ports}
    for n, switch in enumerate(switches):
        if n % SITE:  # one documented cable to the first switch of the site
            there = by_name[switches[n - n % SITE].pk, f"GigabitEthernet1/0/{n % SITE}"]
            here = by_name[switch.pk, "TenGigabitEthernet1/1/1"]
            Cable(a_terminations=[here], b_terminations=[there]).save()
    call_command("rebuild_config_context_cache", verbosity=0)

    # What Oxidized published: the standard's lines, and the whole configuration with a port somebody changed on every tenth.
    observed = {}
    for n, switch in enumerate(Device.objects.order_by("pk")):
        context = switch.get_config_context() | {"device": switch}
        changed = "ntp server 192.0.2.99\n" if n % 10 == 0 else ""
        observed[f"standard/{switch.name}.cfg"] = template.render(context=context) + changed
        lines = template.render(context=context | {"for_push": True})
        if changed:
            lines = lines.replace(" description desk 7\n", " description printer\n")
        ports_with_more = re.sub(
            r"(?m)^ switchport mode access$", r"\g<0>\n spanning-tree portfast", lines
        )
        observed[f"configs/{switch.name}.cfg"] = AROUND.format(ports_with_more)
    expect("the standard renders ports and VLANs", "interface TenGigabitEthernet1/1/4\n" in lines, True)
    files(sources["Observed state"], observed)


def changes(what):
    """The job "Changes made on switches", every three minutes, until it has nothing left."""
    start, runs = time.monotonic(), 0
    while True:
        began = time.monotonic()
        done, failed = follow.run()
        expect("every backup could be looked at", failed, {})
        runs += 1
        if time.monotonic() - began < follow.BUDGET:
            break
    took(what.format(runs=runs), start)
    expect("all of them", SwitchPorts.objects.exclude(digest="").count(), SWITCHES)
    expect("with the changed ones", follow.changed(switches).count(), CHANGED)


def comparison():
    ScriptModule.objects.get_or_create(file_root="scripts", file_path=compliance.SCRIPT[0])
    script = Script.objects.get(module__file_path=compliance.SCRIPT[0], name=compliance.SCRIPT[1])
    asked = {}
    with patch("extras.jobs.ScriptJob.enqueue", side_effect=lambda **what: asked.update(what)):
        compliance.refresh()
    start = time.monotonic()
    script.python_class().run(asked["data"], commit=True)
    took(f"compared with the standard, ends after {asked['job_timeout']} s", start)
    expect("all of them", ConfigCompliance.objects.count(), SWITCHES)
    expect("with the changed ones", ConfigCompliance.objects.filter(status="diff").count(), CHANGED)


def listing():
    with tempfile.TemporaryDirectory() as folder:
        settings = Path(folder, "onboarding.yml")
        settings.write_text("management_networks: [10.0.0.0/8]\n")
        with (
            patch.object(device_list, "SETTINGS", settings),
            patch.object(device_list, "FILE", Path(folder, "devices.yml")),
        ):
            start = time.monotonic()
            expect("all of them are listed", device_list.write()[0], SWITCHES)
            took("device list", start)


def network():
    """The form "Compare with the network": every switch says its uplink leads to the first one of its site, as documented."""
    found = {"aliases": {}, "devices": [], "links": []}
    ip = {switch.pk: str(switch.primary_ip4.address.ip) for switch in switches}
    for n, switch in enumerate(switches):
        found["devices"].append(
            {"address": ip[switch.pk], "name": switch.name, "serial": "", "up": [], "fresh": True}
        )
        if n % SITE:
            first, there = switches[n - n % SITE], f"GigabitEthernet1/0/{n % SITE}"
            ends = (switch, "TenGigabitEthernet1/1/1"), (first, there)
            for (one, port), (other, remote) in (ends, ends[::-1]):
                row = {"address": ip[one.pk], "port": port, "remote": ip[other.pk]}
                found["links"].append(row | {"remote_name": other.name, "remote_port": remote})
    start = time.monotonic()
    notes, cables = compare.compare(found, switches)
    took("compared with the network", start)
    expect("as documented", (dict(notes), cables), ({}, []))


def flows():
    """What Endpoint sync tells Node-RED about neighbors, and the form that suggests descriptions."""
    there = [
        (switch.name, "TenGigabitEthernet1/1/1", descriptions.SWITCH, "core", "GigabitEthernet1/0/1")
        for switch in switches
    ]
    with patch.object(events, "_neighbors", return_value=there), patch.object(events, "_send"):
        start = time.monotonic()
        events.neighbors()
        took("neighbors for the flows", start)
        start = time.monotonic()
        cache.set(jobs.READ, True, 600)  # as after a read of Netdisco
        events.suggestions()
        took("descriptions suggested", start)


def seen(moved, now):
    """Two devices on every port, just seen there; `moved`: every hundredth is one port further, 2: and all have another name and
    address."""
    rows = []
    for n, switch in enumerate(switches):
        for port in range(PORTS):
            for item in range(2):
                number = (n * PORTS + port) * 2 + item
                on = (port + 1) % PORTS + 1 if moved and number % 100 == 0 else port + 1
                mac = ":".join(f"{0x020000000000 + number:012x}"[i : i + 2] for i in range(0, 12, 2))
                where = {"switch": switch.name, "port": f"GigabitEthernet1/0/{on}", "vlan": 10}
                name = {"ip": str(FIRST + number), "hostname": f"pc-{number}.example.org"}
                if moved == 2:
                    name = {"ip": str(FIRST + number + ENDPOINTS), "hostname": f"new-{number}"}
                rows.append({"mac": mac, **where, **name, "seen": now})
    return rows


def places(what, moved, now):
    rows, polled, start = seen(moved, now), {switch.name for switch in switches}, time.monotonic()
    sync.apply(rows, source="netdisco", uplinks=set(), polled=polled, now=now)
    took(f"{len(rows)} devices on their ports, {what}", start)
    current = Endpoint.objects.filter(status__in=CURRENT, observed=now)
    expect("all of them", (len(rows), current.count()), (ENDPOINTS, ENDPOINTS))


def page():
    admin = get_user_model().objects.create_superuser("scale", "scale@example.org", "x")
    client = Client(HTTP_HOST="localhost")
    client.force_login(admin)
    branch = Branch(name="scale", owner=admin)
    branch.save(provision=False)
    start = time.monotonic()
    branch.provision(user=admin)
    took("a branch made", start)
    branch.refresh_from_db()
    one = VLAN.objects.filter(site=switches[0].site, vid=VLANS[0]).first()
    answer = client.patch(
        f"/api/ipam/vlans/{one.pk}/",
        {"name": "guests"},
        content_type="application/json",
        headers={"X-NetBox-Branch": branch.schema_id},
    )
    expect("a VLAN renamed in it", answer.status_code, 200)
    start = time.monotonic()
    page = client.get(f"/plugins/netops/branch-changes/?_branch={branch.schema_id}")
    took(f"the page with that change on the {SITE} switches of a site", start)
    html = page.content.decode()
    expect("every one of them", (page.status_code, html.count("+  name guests")), (200, SITE))
    expect("and none a push would refuse", html.count("A push would be refused"), 0)
    boss = get_user_model().objects.create_superuser("boss-adm", "boss@example.org", "x")
    with tempfile.TemporaryDirectory() as folder:
        access, settings = Path(folder, "access.yml"), Path(folder, "onboarding.yml")
        access.write_text("people:\n  one: {operator: scale}\n  boss: {privileged: boss-adm}\n")
        settings.write_text("management_networks: [10.0.0.0/8]\n")
        with patch.object(approval, "ACCESS", access), patch.object(device_list, "SETTINGS", settings):
            for what in ("merge", "revert"):
                start = time.monotonic()
                getattr(Branch.objects.get(pk=branch.pk), what)(user=boss)
                took(f"{what} of that branch", start)
                name = VLAN.objects.get(pk=one.pk).name
                expect("done", name, "guests" if what == "merge" else "users-10")


alone(prepare)
switches = list(Device.objects.order_by("pk"))
CHANGED, ENDPOINTS = len(range(0, SWITCHES, 10)), SWITCHES * PORTS * 2
alone(changes, "every backup looked at for the first time, in {runs} runs")
alone(changes, "nothing new")
alone(comparison)
alone(listing)
first = timezone.now()
for what, moved, minutes in (("first read", 0, 0), ("found again", 0, 10), ("1% moved", 1, 20)):
    alone(places, what, moved, first + timedelta(minutes=minutes))
expect("Netdisco is away: none is certain", sync.unconfirmed(), ENDPOINTS)
alone(places, "Netdisco is back", 1, first + timedelta(minutes=60))
alone(places, "all with another address and name", 2, first + timedelta(minutes=70))
alone(network)
alone(flows)
alone(page)
print("SCALE PASSED")
