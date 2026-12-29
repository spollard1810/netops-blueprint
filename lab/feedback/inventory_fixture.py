"""Run via manage.py shell only inside the disposable feedback NetBox, never on an installation."""

import json
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from core.models import ObjectType
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from django.test import Client
from django.utils import timezone
from ipam.models import VLAN
from netbox_branching.models import Branch
from netops_netbox import approval, device_list
from netops_netbox.models import Endpoint
from users.models import ObjectPermission, Token, User


def _seed():
    if (
        Device.objects.exists()
        or Site.objects.exists()
        or User.objects.exists()
        or VLAN.objects.exists()
    ):
        raise RuntimeError("Refusing a nonempty NetBox")
    for name in ("fixture-author", "fixture-author-adm", "fixture-reviewer"):
        User.objects.create_superuser(name, password=None)
    maker = Manufacturer.objects.create(name="Lab", slug="lab")
    device = Device.objects.create(
        name="lab-switch",
        serial="LAB-42",
        asset_tag="device-42",
        site=Site.objects.create(name="Lab", slug="lab"),
        role=DeviceRole.objects.create(name="Access", slug="access"),
        device_type=DeviceType.objects.create(manufacturer=maker, model="Switch", slug="switch"),
    )
    port, other = [
        Interface.objects.create(device=device, name=f"GigabitEthernet1/0/{n}", type="1000base-t")
        for n in (24, 23)
    ]
    reader = User.objects.create_user("feedback-reader", password=None)
    for model, constraints in (
        (Device, {"id": device.pk}),
        (Interface, {"id": port.pk}),
        (Endpoint, {"device_id": device.pk, "mac": "02:00:00:00:01:01"}),
    ):
        permission = ObjectPermission.objects.create(
            name=f"Lab {model.__name__}", actions=["view"], constraints=constraints
        )
        permission.object_types.add(ObjectType.objects.get_for_model(model))
        reader.object_permissions.add(permission)
    token = Token.objects.create(
        user=reader, version=2, write_enabled=False, expires=timezone.now() + timedelta(minutes=30)
    )
    return {
        "device_id": device.pk,
        "port_id": port.pk,
        "other_id": other.pk,
        "authorization": token.get_auth_header_prefix() + token.token,
    }


def _stage(name, author, port):
    branch = Branch(name=name, owner=author)
    branch.save(provision=False)
    branch.provision(user=author)
    branch.refresh_from_db()
    client = Client(HTTP_HOST="localhost")
    client.force_login(author)
    headers = {"X-NetBox-Branch": branch.schema_id}
    if name == "initial":
        response = client.post(
            "/api/ipam/vlans/",
            [{"vid": vid, "name": f"Lab {vid}"} for vid in (110, 120)],
            content_type="application/json",
            headers=headers,
        )
        if response.status_code != 201:
            raise RuntimeError(f"Staging VLANs: HTTP {response.status_code}")
        vlan = next(row["id"] for row in response.json() if row["vid"] == 120)
    else:
        vlan = None if name == "missing" else VLAN.objects.get(vid=110).pk
    response = client.patch(
        f"/api/dcim/interfaces/{port.pk}/",
        {"mode": "tagged" if name == "trunk" else "access", "untagged_vlan": vlan},
        content_type="application/json",
        headers=headers,
    )
    if response.status_code != 200:
        raise RuntimeError(f"Staging interface: HTTP {response.status_code}")
    return branch


def _fixture(action):
    if os.environ.get("DB_NAME") != "feedback" or os.environ.get("DB_HOST") != "inventory-db":
        raise RuntimeError("Requires the feedback guest database")
    result = _seed() if action == "initial" else {}
    author = User.objects.get(username="fixture-author")
    reviewer = User.objects.get(username="fixture-reviewer")
    port = Interface.objects.get(device__asset_tag="device-42", name="GigabitEthernet1/0/24")
    if action == "merge":
        branch = Branch.objects.get(name="pending")
    else:
        branch = _stage(action, author, port)
    with TemporaryDirectory() as temp:
        device_list.SETTINGS = Path(temp) / "onboarding.yml"
        device_list.SETTINGS.write_text("management_networks: [192.0.2.0/24]\n")
        approval.ACCESS = Path(temp) / "access.yml"
        # Two people: merging counts only for a listed privileged account of somebody else.
        approval.ACCESS.write_text(
            "people:\n"
            "  author: {operator: fixture-author, privileged: fixture-author-adm}\n"
            "  reviewer: {operator: fixture-operator, privileged: fixture-reviewer}\n"
        )
        if action == "pending":
            try:
                branch.merge(user=User.objects.get(username="fixture-author-adm"))
            except PermissionError as error:
                if "somebody else has to merge" not in str(error):
                    raise
            else:
                raise AssertionError("Author merged their own change")
        else:
            branch.merge(user=reviewer)
    return result


# The guest captures stdout privately. Only the reader's expiring credential leaves this container.
print(json.dumps(_fixture(os.environ["FEEDBACK_ACTION"])))
