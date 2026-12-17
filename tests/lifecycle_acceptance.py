"""Run under the disposable NetBox acceptance transaction, not against an installed tenant."""

import os
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import urlsplit

import psycopg
from django.conf import settings

from lab.swis import simulator
from netops import change, portmap, provision, site_map, solarwinds
from netops_inventory import source, swis


def exercise(root, devices, api):
    order, hardware = provision.read(root / "examples/CHG-4100.yml", devices, root / "catalog")
    reviewed = provision.register(order, hardware, None)
    assert not api.one("dcim/devices", name=order.device.name)
    pk = provision.register(order, hardware, reviewed["sha256"])["netbox_id"]
    assert not provision.register(order, hardware, None)["plan"]["actions"]
    assert api.api("GET", f"dcim/devices/{pk}")["status"]["value"] == "planned"
    with simulator() as (state, env), patch.dict(os.environ, env):
        try:
            solarwinds.enroll(order, hardware, devices, None)
        except ValueError as exc:
            assert "approval" in str(exc)
        else:
            raise AssertionError("planned device must not enter monitoring")
        tag = api.api(
            "POST", "extras/tags", json={"name": "SolarWinds approved", "slug": "solarwinds-approved"}
        )
        api.api("PATCH", f"dcim/devices/{pk}", json={"status": "active", "tags": [tag["id"]]})
        plan = solarwinds.enroll(order, hardware, devices, None)
        result = solarwinds.enroll(order, hardware, devices, plan["sha256"])
        assert result["inventory_proposal"]["source_id"] == "14"
        approved = replace(order.device, source_id="14")
        assert (
            source.proposal([approved], swis.approved_nodes([approved]))[0]["address"]
            == order.device.address
        )
        assert len(state.pollers) == 4 and len(state.nodes) == 14
        repeat = solarwinds.enroll(replace(order, node_id=14), hardware, devices, None)["plan"]
        assert not repeat["create"] and not repeat["pollers"] and not repeat["bind"]
    print(
        "Planned admission, monitoring gate, HTTPS SWIS enrollment and reverse NodeID reconciliation passed"
    )

    fields = portmap.schema(api)
    assert portmap.publish(api, fields, change.digest(fields)) == 2
    device = devices[4]
    switch = api.one("dcim/devices", name=device.name)
    tag = api.one("extras/tags", slug="netdisco-approved")
    api.api("PATCH", f"dcim/devices/{switch['id']}", json={"tags": [tag["id"]]})
    policy = portmap.scope(root / "examples/ports/lab.yml", devices)["switches"][device.name]
    key = "02:00:00:00:00:01"

    def sync():
        changes = portmap.plan(api, device, policy)
        return portmap.publish(api, changes, change.digest(changes))

    with psycopg.connect(
        host="postgres",
        dbname="netdisco",
        user="netdisco",
        password=os.environ["LAB_ND_PASSWORD"],
        autocommit=True,
    ) as db:
        db.execute(
            "INSERT INTO device(ip,serial,last_macsuck) VALUES ('192.0.2.5','LAB1004',now() AT TIME ZONE 'UTC') "
            "ON CONFLICT (ip) DO UPDATE SET last_macsuck=excluded.last_macsuck WHERE device.serial='LAB1004'"
        )
        for port in policy["ports"]:
            db.execute(
                "INSERT INTO device_port(ip,port) VALUES ('192.0.2.5',%s) ON CONFLICT DO NOTHING",
                (port,),
            )
        db.execute("DELETE FROM node WHERE switch='192.0.2.5' AND mac=%s", (key,))
        db.execute(
            "INSERT INTO node(mac,switch,port,vlan,active,time_last) VALUES (%s,'192.0.2.5','Ethernet1','20',true,now() AT TIME ZONE 'UTC')",
            (key,),
        )
        assert sync() == 1 and sync() == 0
        old = api.one("dcim/interfaces", cf_nd_macs=key)
        assert old["name"] == "Ethernet1" and key in old["custom_fields"]["nd_macs"]
        api.api("PATCH", f"dcim/interfaces/{old['id']}", json={"description": "Owned by operations"})
        db.execute("UPDATE node SET port='Ethernet4' WHERE mac=%s", (key,))
        assert sync() == 2 and sync() == 0
        assert api.one("dcim/interfaces", cf_nd_macs=key)["name"] == "Ethernet4"
        after = api.api("GET", f"dcim/interfaces/{old['id']}")
        assert not after["custom_fields"]["nd_macs"] and after["description"] == "Owned by operations"
    print(
        "Real Netdisco schema → NetBox MAC filter, movement, metadata preservation and repeat sync passed"
    )
    assert settings.MEDIA_ROOT == "/opt/netbox/netbox/media"
    check_views(root, api, devices, key, old)


def check_views(root, api, devices, key, old):
    attachment = None
    for folder in ("initial", "updated"):
        path = root / folder / "lab"
        plan = site_map.publish(api, devices, path, None)
        result = site_map.publish(api, devices, path, plan["sha256"])
        if attachment:
            assert result["attachment"] == attachment
        attachment = result["attachment"]
        assert site_map.publish(api, devices, path, None)["status"] == "already converged"
    import re
    from html import unescape

    from django.contrib.auth import get_user_model
    from django.test import Client

    browser = Client(HTTP_HOST="localhost")
    browser.force_login(get_user_model().objects.get(username="acceptance-only"))
    detail = browser.get(f"/dcim/interfaces/{old['id']}/")
    assert detail.status_code == 200 and b"Owned by operations" in detail.content
    current = api.one("dcim/interfaces", cf_nd_macs=key)
    detail = browser.get(f"/dcim/interfaces/{current['id']}/")
    assert detail.status_code == 200 and key.encode() in detail.content
    site = api.one("dcim/sites", slug="lab")
    page = browser.get(f"/dcim/sites/{site['id']}/")
    assert page.status_code == 200
    panel_url = re.search(r'hx-get="(/extras/image-attachments/\?[^"]+)"', page.content.decode())
    assert panel_url, "missing site attachment panel"
    panel = browser.get(unescape(panel_url[1]), HTTP_HX_REQUEST="true")
    link = f"/extras/image-attachments/{attachment}/"
    assert panel.status_code == 200 and link.encode() in panel.content
    view = browser.get(link)
    assert view.status_code == 200 and site_map.NAME.encode() in view.content
    image = api.api("GET", f"extras/image-attachments/{attachment}")
    assert image["image_width"] > 0 and image["image_height"] > 0
    assert b'<img src="/media/' in view.content
    media = urlsplit(image["image"]).path
    response = browser.get(media)
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == (path / "observed.png").read_bytes()
    assert Client(HTTP_HOST="localhost").get(media).status_code in (302, 403, 404)
    print("Native NetBox site image and interface MAC views rendered for a lab administrator")
    print("Site PNG attachment creation, in-place diagram replacement and idempotency passed")
