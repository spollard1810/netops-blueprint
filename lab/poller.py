"""Disposable guest only. Real AWX, real NetBox, simulated SolarWinds."""

import json
import shutil
from pathlib import Path

import requests

from lab.swis import simulator
from tools import identity, poller, synchronize
from tools.identity import STATE, save
from tools.provision_apps import call


def exercise():
    if Path.cwd() != Path("/srv/netops") or not (STATE / "disposable-vm").exists():
        raise RuntimeError("guest only")
    client = requests.Session()
    client.trust_env = False
    origin = "http://127.0.0.1:8081/api/"
    admin = call(
        client,
        "POST",
        origin + "users/tokens/provision/",
        json={"username": "bootstrap", "password": identity.password("netbox"), "version": 2},
    )
    client.headers["Authorization"] = f"Bearer nbt_{admin['key']}.{admin['token']}"

    def api(method, path, **params):
        return call(client, method, origin + path + "/", **params)

    def ensure(path, search, body):
        found = api("GET", path, params=search)["results"]
        assert len(found) <= 1
        return (found[0] if found else api("POST", path, json=body))["id"]

    try:
        manufacturer = ensure(
            "dcim/manufacturers", {"slug": "cisco"}, {"name": "Cisco", "slug": "cisco"}
        )
        model = ensure(
            "dcim/device-types",
            {"slug": "test-c9300"},
            {"manufacturer": manufacturer, "model": "Catalyst 9300-24T", "slug": "test-c9300"},
        )
        site = ensure("dcim/sites", {"slug": "harbor"}, {"slug": "harbor", "name": "Harbor"})
        role = ensure(
            "dcim/device-roles",
            {"slug": "access"},
            {"name": "Access", "slug": "access", "color": "00bcd4"},
        )
        device = ensure(
            "dcim/devices",
            {"name": "access-14"},
            {
                "name": "access-14",
                "device_type": model,
                "site": site,
                "role": role,
                "status": "active",
                "serial": "GUEST14",
                "comments": "Local note",
                "tags": [{"slug": "solarwinds-approved"}],
            },
        )
        port = ensure(
            "dcim/interfaces",
            {"device_id": device, "name": "mgmt"},
            {"name": "mgmt", "device": device, "type": "virtual", "mgmt_only": True},
        )
        ip = ensure(
            "ipam/ip-addresses",
            {"address": "192.0.2.140"},
            {
                "address": "192.0.2.140/32",
                "assigned_object_type": "dcim.interface",
                "assigned_object_id": port,
            },
        )
        api("PATCH", f"dcim/devices/{device}", json={"primary_ip4": ip})
        with simulator(appliance=True) as (state, env):
            cfg = synchronize.configuration()
            source = "orion-lab"
            shutil.copyfile(env["REQUESTS_CA_BUNDLE"], STATE / "mock.crt")
            cfg["sources"][source] = {
                "enabled": True,
                "url": env["SWIS_URL"],
                "kind": "solarwinds",
                "ca_file": "/srv/netops/state/mock.crt",
            }
            save(STATE / "lab-source.json", cfg)
            synchronize.install_config(STATE / "lab-source.json")
            root = json.loads((STATE / "escrow/vault.json").read_text())["root_token"]
            for scope in ("writers", "sources"):
                identity.vault(
                    "netops/data/" + scope + "/" + source,
                    {"data": {"username": "lab", "password": env["SWIS_PASSWORD"]}},
                    root,
                )
            policy = {
                "mode": "plan",
                "source": source,
                "import": [
                    {
                        "node_id": 1,
                        "name": "access-01",
                        "address": "192.0.2.1",
                        "machine_type": "Catalyst 9300-24T",
                        "site": "harbor",
                        "role": "access",
                        "device_type": "test-c9300",
                    }
                ],
                "enroll": [
                    {
                        "device_id": device,
                        "name": "access-14",
                        "address": "192.0.2.140",
                        "serial": "GUEST14",
                        "engine_id": 1,
                    }
                ],
            }

            def execute(mode):
                save(STATE / "rehearsal.json", dict(policy, mode=mode))
                poller.control("bind", STATE / "rehearsal.json")
                return poller.control("run")

            report = execute("plan")
            assert report["planned"] == 2 and len(state.nodes) == 13
            report = execute("apply")
            assert (
                report["created_nodes"] == report["created_devices"] == report["bound_ids"] == 1
                and report["created_pollers"] == 2
            )
            assert api("GET", f"dcim/devices/{device}")["comments"] == "Local note"
            assert api("GET", "dcim/devices", params={"cf_orion_key": "orion-lab:1"})["count"] == 1
            assert api("GET", "dcim/devices", params={"cf_orion_key": "orion-lab:14"})["count"] == 1
            assert not any(poller.control("run").values())
            assert len(state.nodes) == 14 and len(state.pollers) == 2
            print("PASS AWX read-only plan, two-way write, owner preservation, verified convergence")
    finally:
        api("DELETE", f"users/tokens/{admin['id']}")
        poller.control("pause")


if __name__ == "__main__":
    exercise()
