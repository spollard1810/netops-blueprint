"""Run via manage.py shell only in a disposable NetBox instance. Rolls back the test transaction."""

import os
from pathlib import Path

from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework.test import APIClient

from netops import netbox, topology
from netops.catalog import definition
from netops.model import Facts, inventory, load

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
        applied = netbox.sync(records, apply=True)
        assert applied and not netbox.sync(records)
        links = load(root / "examples/links.yml")
        assert len(topology.cables(devices, links, apply=True)) == 2
        assert not topology.cables(devices, links)
        print("Converged:", len(records), "devices,", len(applied), "REST writes, 2 cables")
        transaction.set_rollback(True)


accept()
