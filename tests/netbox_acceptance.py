"""Run via manage.py shell only in a disposable NetBox instance. Rolls back the test transaction."""

import os
from pathlib import Path

from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework.test import APIClient

from netops import netbox, topology
from netops.catalog import definition
from netops_inventory.model import PLATFORMS, Device, Facts, inventory, load

root = Path("/tmp/netops-acceptance")


def accept():
    if os.environ.get("DISPOSABLE_NETBOX") != "1":
        raise RuntimeError("disposable NetBox required")
    devices = inventory(root / "examples/inventory.yml")
    facts = load(root / "examples/facts.json")
    records = []
    for device in devices:
        observed = Facts(**facts[device.name])
        records.append((device, observed, definition(root / "catalog", device, observed)))
    client = APIClient()

    def api(self, method, path, **kwargs):
        response = getattr(client, method.lower())(
            "/api/" + path + "/",
            kwargs.get("json", kwargs.get("params")),
            format="json",
            HTTP_HOST="localhost",
        )
        if not 200 <= response.status_code < 300:
            raise AssertionError((method, path, response.status_code, response.content[:500]))
        return response.json()

    with transaction.atomic():
        user = get_user_model().objects.create_superuser(
            username="acceptance-only", email="ci@example.invalid", password=None
        )
        client.force_authenticate(user=user)
        netbox.NetBox.api = api
        os.environ.update(NETBOX_URL="https://localhost", NETBOX_TOKEN="unused")
        planned = netbox.sync(records)
        applied = netbox.sync(records, apply=True, expected=planned)
        assert applied and not netbox.sync(records)
        links = load(root / "examples/links.yml")
        cabling = topology.cables(devices, links)
        assert len(topology.cables(devices, links, apply=True, expected=cabling)) == 2
        assert not topology.cables(devices, links)
        print("Converged:", len(records), "devices,", len(applied), "REST writes, 2 cables")
        if os.environ.get("LIVE_FRR") == "1":
            # Register the virtual hardware only in this disposable process. No physical port inference.
            PLATFORMS["frr"] = "FRRouting"
            hardware = {
                "manufacturer": "FRRouting",
                "model": "FRR lab router",
                "slug": "frr-lab-router",
                "u_height": 0,
                "is_full_depth": False,
            }
            live = []
            for i, row in enumerate(load(root / "observed.json"), 1):
                device = Device(
                    row["name"], row["address"], "frr", "lab", "router", hardware["model"], str(100 + i)
                )
                facts = Facts(device.model, f"LAB-AS{row['asn']}", row["version"].split()[1])
                live.append((device, facts, hardware))
            assert len(live) == len(devices)
            writes = netbox.sync(live, apply=True, expected=netbox.sync(live))
            assert writes and not netbox.sync(live)
            print("Live FRR converged:", len(live), "routers,", len(writes), "REST writes")
        transaction.set_rollback(True)


accept()
