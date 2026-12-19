"""Run via manage.py shell only in a disposable NetBox instance. Rolls back the test transaction."""

import os
from pathlib import Path

import yaml
from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework.test import APIClient

from netops import (
    bootstrap,
    camera_sync,
    change,
    diagnostics,
    netbox,
    recorders,
    topology,
)
from netops.catalog import definition
from netops_inventory.model import PLATFORMS, Device, Facts, Platform, inventory, load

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
        from django.core.files.uploadedfile import SimpleUploadedFile

        data = kwargs.get("json", kwargs.get("params"))
        if "files" in kwargs:
            data = dict(kwargs["data"], image=SimpleUploadedFile(*kwargs["files"]["image"]))
        response = getattr(client, method.lower())(
            "/api/" + path + "/",
            data,
            format="multipart" if "files" in kwargs else "json",
            HTTP_HOST="localhost",
        )
        if not 200 <= response.status_code < 300:
            raise AssertionError((method, path, response.status_code, response.content[:500]))
        return response.json()

    with transaction.atomic():
        user = get_user_model().objects.create_superuser(
            username="acceptance-only", email="ci@example.invalid", password=None
        )
        from users.models import Token

        token = Token.objects.create(version=2, user=user, write_enabled=True)
        client.force_authenticate(user=user, token=token)
        netbox.NetBox.api = api
        os.environ.update(NETBOX_URL="https://localhost", NETBOX_TOKEN="unused")
        planned = netbox.sync(records)
        applied = netbox.sync(records, apply=True, expected=planned)
        assert applied and not netbox.sync(records)
        # Exercise native device filters, pagination and primary IPs on disposable DCIM records.
        pins = {
            d.name: {
                "netbox_id": netbox.NetBox().one("dcim/devices", name=d.name)["id"],
                "address": d.address,
                "serial": f.serial,
            }
            for d, f, _ in records[:2]
        }
        assert not recorders.verify(pins)["conflicts"]
        pins[devices[0].name]["address"] = "192.0.2.240"
        assert recorders.verify(pins)["conflicts"] == [
            {"recorder": devices[0].name, "fields": ["address"]}
        ]
        print("Read-only NetBox target match and drift checks passed")
        from netops import intent, intent_netbox

        nb = netbox.NetBox()
        # Stand-in for `automation/netbox-objects.yml` (Ansible is not part of this harness).
        data = yaml.safe_load((root / "gitops/netbox/custom-fields.yml").read_text(encoding="utf-8"))
        for choices in data["custom_field_choice_sets"]:
            nb.api("POST", "extras/custom-field-choice-sets", json=choices)
        for field in data["custom_fields"]:
            nb.api(
                "POST",
                "extras/custom-fields",
                json=field
                | ({"choice_set": {"name": field["choice_set"]}} if "choice_set" in field else {}),
            )
        assert not camera_sync.missing_fields(nb)
        fields = intent_netbox.filters(nb)
        intent_netbox.apply(nb, fields, change.digest(fields))
        assert not intent_netbox.filters(nb)["actions"]
        target = devices[0]
        spec = intent.resolve(target, root / "examples/intent/policy.yml", root / "intent")
        path = f"dcim/devices/{pins[target.name]['netbox_id']}"
        nb.api(
            "PATCH",
            path,
            json={"local_context_data": {"other_owner": {"enabled": True}}, "comments": "Retain owner"},
        )
        document = intent_netbox.plan(nb, spec)
        intent_netbox.apply(nb, document, change.digest(document), spec)
        assert not intent_netbox.plan(nb, spec)["actions"]
        report = {
            "device": target.name,
            "status": "drift",
            "revision": spec["revision"],
            "observed": "c" * 40,
            "captured": "2026-12-16T12:00:00+00:00",
            "valid_until": "2026-12-16T14:00:00+00:00",
            "resources": {"ntp": {"state": "drift", "owner": "network", "severity": "medium"}},
        }
        assert intent_netbox.publish(nb, spec, report) == 1
        assert intent_netbox.publish(nb, spec, report) == 0
        row = nb.one("dcim/devices", filter="netops-intent-drift", site="lab")
        assert row["comments"] == "Retain owner" and row["local_context_data"]["other_owner"]["enabled"]
        assert row["custom_fields"]["ni_state"] == "drift"
        print("Intent: scoped local context, native Jinja, report, site filter and idempotency passed")
        nb = netbox.NetBox()
        target = devices[0]
        pin = {"serial": facts[target.name]["serial"]}
        try:
            bootstrap.admitted(target, pin)
        except ValueError:
            pass
        else:
            raise AssertionError("Active is not permission to poll")
        tags = [
            nb.api("POST", "extras/tags", json={"name": name, "slug": name})["id"]
            for name in ("netdisco-approved", "mac-notify-approved")
        ]
        nb.api("PATCH", f"dcim/devices/{pins[target.name]['netbox_id']}", json={"tags": tags})
        bootstrap.admitted(target, pin, write=True)
        print("NetBox denied untagged switch and accepted reviewed identity and tags")
        from users.models import Group

        group = Group.objects.create(name="campus-test-viewers")
        profile = diagnostics.profile(
            {
                "camera": "camera",
                "recorder": "recorder",
                "switches": ["access", "leaf"],
                "netdisco": "https://netdisco.example.org",
                "awx": "https://awx.example.org",
                "http_template": 42,
                "readers": {group.name: ["lab"]},
            }
        )
        for part in ("views", "access"):
            plan = diagnostics.plan(nb, profile, part)
            diagnostics.apply(nb, plan, change.digest(plan))
            assert not diagnostics.plan(nb, profile, part)["actions"]
        from unittest.mock import patch

        # Reuse a lab device type and the new camera role for scoped search.
        nvr = devices[1]
        pin = pins[nvr.name]
        parent = nb.api("GET", f"dcim/devices/{pin['netbox_id']}")
        pin.update(
            camera_type_id=parent["device_type"]["id"],
            camera_role_id=nb.one("dcim/device-roles", slug="camera")["id"],
            camera_sites=["lab"],
        )
        entries = {"recorders": {nvr.name: pin}}
        row = {
            "name": nvr.name + ".Dock",
            "external_id": "c01",
            "serial": "L001",
            "address": "192.0.2.101",
            "mac": "02:00:00:00:00:01",
            "match": "Netdisco IP",
            "issues": [],
            "poe": {"status": "deliveringPower", "discovery": "2026-01-01T11:55:00+00:00"},
            "last": {
                "device": "leaf-01",
                "port": "Ethernet1",
                "vlan": "20",
                "seen": "2026-01-01T12:00:00+00:00",
            },
        }
        source = {nvr.name: {"status": "Available", "checked": "2026-01-01T12:00:00+00:00"}}
        with (
            patch.dict(os.environ, UPDATER_DSN="disposable"),
            patch.object(camera_sync.cameras, "sources", return_value=source),
            patch.object(camera_sync.cameras, "observations", return_value=[row]) as observations,
        ):

            def project():
                doc = {"url": nb.url, **camera_sync.plan(nb, devices, entries, nvr.name)}
                camera_sync.publish(nb, doc, change.digest(doc))
                return doc

            check = camera_sync.preflight(nb, devices, entries, nvr.name)
            assert check["create"] == 1 and not check["blocked"] and "sha256" not in check
            assert not nb.one("dcim/devices", cf_cam_mac=row["mac"])
            assert len(project()["create"]) == 1
            repeat = project()
            assert not repeat["create"] and not repeat["update"], repeat
            camera = nb.one("dcim/devices", cf_cam_mac=row["mac"])
            assert camera["name"] == row["name"]
            nb.api("PATCH", f"dcim/devices/{camera['id']}", json={"comments": "owner notes"})
            row["last"].update(device="leaf-02", port="Ethernet5", seen="2026-01-01T12:02:00+00:00")
            assert len(project()["update"]) == 1
            moved = nb.one("dcim/devices", cf_cam_switch="leaf-02")
            assert (
                moved["comments"] == "owner notes" and moved["custom_fields"]["cam_port"] == "Ethernet5"
            )
            assert moved["custom_fields"]["cam_external_id"] == "c01" and not project()["update"]
            print("Native camera list, MAC search, movement, owner data and idempotency passed")
            assert nb.one("dcim/devices", filter="nd-seen", site="lab", q="Dock")["id"] == camera["id"]
            assert not nb.one("dcim/devices", filter="nd-exceptions", site="lab")
            assert not nb.one("dcim/devices", filter="nd-cameras", cf_cam_switch="leaf-0")
            row["last"]["stale"] = True
            project()
            assert nb.one("dcim/devices", filter="nd-exceptions", site="lab")["id"] == camera["id"]
            other = nb.api(
                "POST", "dcim/sites", json={"name": "Second campus", "slug": "second-campus"}
            )
            pin["camera_sites"].append("second-campus")
            remote = dict(
                row,
                name=nvr.name + ".Remote",
                external_id="c02",
                serial="L002",
                site="second-campus",
                mac=None,
                last=None,
                issues=["no verified MAC mapping"],
            )
            observations.return_value = [row, dict(remote, name=nvr.name)]
            collision = camera_sync.preflight(nb, devices, entries, nvr.name)
            assert collision["blocked"] and "name already exists" in collision["reason"]
            observations.return_value = [row, remote]
            assert len(project()["create"]) == 1
            assert nb.one("dcim/devices", name=remote["name"])["site"]["id"] == other["id"]
            observations.return_value = [row]
            held = camera_sync.preflight(nb, devices, entries, nvr.name)
            assert held["blocked"] and held["missing"] == 1
            print("Read-only camera preflight, multi-site placement and shrink hold passed")
            hidden = nb.api(
                "POST",
                "dcim/devices",
                json={
                    "name": "Annex.Dock",
                    "site": other["id"],
                    "role": pin["camera_role_id"],
                    "device_type": pin["camera_type_id"],
                },
            )
            assert nb.one("dcim/devices", filter="nd-unclassified")["id"] == hidden["id"]
            viewer = get_user_model().objects.create_user(username="campus-reader", password=None)
            viewer.groups.add(group)
            client.force_authenticate(user=viewer)
            assert nb.one("dcim/devices", filter="nd-cameras", q="Dock")["id"] == camera["id"]
            assert not nb.one("dcim/devices", filter="nd-cameras", q="Remote")
            assert not nb.one("dcim/devices", site="second-campus")
            assert not viewer.has_perm("dcim.change_device")
            client.force_authenticate(user=user)
            print("Scoped diagnostics filters, exact switch and reader isolation passed")
        links = load(root / "examples/links.yml")
        cabling = topology.cables(devices, links)
        assert len(topology.cables(devices, links, apply=True, expected=cabling)) == 2
        assert not topology.cables(devices, links)
        print("Converged:", len(records), "devices,", len(applied), "REST writes, 2 cables")
        if os.environ.get("LIVE_FRR") == "1":
            # Register the virtual hardware only in this disposable process. No physical port inference.
            PLATFORMS["frr"] = Platform("FRRouting")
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
        if os.environ.get("LIFECYCLE_LAB") == "1":
            from lifecycle_acceptance import exercise

            exercise(root, devices, nb)
        transaction.set_rollback(True)


accept()
