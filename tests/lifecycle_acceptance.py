"""Run under the disposable NetBox acceptance transaction, not against an installed tenant."""

import os
from dataclasses import replace
from unittest.mock import patch

from connectors.netdisco import connector as netdisco
from lab.swis import simulator
from netops import provision, solarwinds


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
        assert len(state.pollers) == 4 and len(state.nodes) == 14
        repeat = solarwinds.enroll(replace(order, node_id=14), hardware, devices, None)["plan"]
        assert not repeat["create"] and not repeat["pollers"] and not repeat["bind"]
    # Registering a ticket cannot manufacture an independent observation or a polling grant.
    assert not netdisco.topology()["switches"]
    print(
        "Planned admission, monitoring gate, HTTPS SWIS enrollment and empty Netdisco inventory passed"
    )
