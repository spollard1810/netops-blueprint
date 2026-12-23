"""Run under the disposable NetBox acceptance transaction, not against an installed tenant."""

import os
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings

from connectors.solarwinds import connector as swis
from lab.swis import simulator
from netops import provision, site_map, solarwinds
from netops_inventory import source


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

    assert settings.MEDIA_ROOT == "/opt/netbox/netbox/media"
    check_views(root, api, devices)


def check_views(root, api, devices):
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
    print("Native NetBox site image view rendered for a lab administrator")
    print("Site PNG attachment creation, in-place diagram replacement and idempotency passed")
