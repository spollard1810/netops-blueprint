"""NetBox's real API called in-process, for the checks that run inside a throwaway NetBox (lab/*_check.py)."""

import yaml
from core.models import ObjectType
from dcim.models import Device
from django.contrib.auth import get_user_model
from extras.models import CustomField
from rest_framework.test import APIClient
from users.models import Group, ObjectPermission

from netops.netbox import NetBox

writes = []  # (method, path) since the last clear()


def prepare(*fields):
    """Refuse a NetBox in use; create the named custom fields on devices and an administrator to call as."""
    if Device.objects.exists():
        raise SystemExit("not an empty NetBox; refusing")
    for name in fields:
        field, _ = CustomField.objects.get_or_create(name=name, defaults={"type": "text"})
        field.object_types.set([ObjectType.objects.get(app_label="dcim", model="device")])
    client.force_authenticate(get_user_model().objects.create_superuser("lab-check", password=None))


def groups(path="/src/gitops/netbox/access.yml"):
    """The groups with exactly the rights this platform gives them: {name: group}."""
    made, found = {}, {}
    with open(path, encoding="utf-8") as file:
        wanted = yaml.safe_load(file)["groups"]
    for name, spec in wanted.items():
        found[name] = Group.objects.create(name=name)
        for right in spec["permissions"]:
            if right["name"] not in made:
                made[right["name"]] = item = ObjectPermission.objects.create(
                    name=right["name"], actions=right["actions"], constraints=right.get("constraints")
                )
                item.object_types.set(
                    ObjectType.objects.get_by_natural_key(*kind.split("."))
                    for kind in right["object_types"]
                )
            made[right["name"]].groups.add(found[name])
    return found


client = APIClient(headers={"host": "localhost"})


class Api(NetBox):
    """netops.netbox.NetBox without HTTPS in between."""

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


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label)
