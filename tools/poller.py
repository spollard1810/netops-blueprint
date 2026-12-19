"""Bind a policy to a single non-concurrent AWX template. No survey or job-time overrides."""

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import requests
import yaml

from automation.reconcile import validate
from netops_inventory.model import load

from . import identity, synchronize
from .identity import STATE, save
from .provision_apps import call

API = "http://127.0.0.1:18084/api/v2/"
NAME = "NetOps | SolarWinds reconciliation"
KIND = "NetOps | Poller identity"


def admin():
    s = requests.Session()
    s.trust_env = False
    s.auth = ("admin", (STATE / "awx.password").read_text())
    return s


def expected():
    """The reviewed template definition in gitops/awx/job-templates.yml."""
    doc = yaml.safe_load(Path("gitops/awx/job-templates.yml").read_text(encoding="utf-8"))
    return next(item for item in doc["job_templates"] if item["name"] == NAME)


def lookup(api, resource, name):
    found = api("GET", resource, params={"name": name})["results"]
    if len(found) != 1:
        raise ValueError(f"apply gitops/awx first (automation/awx-objects.yml): {resource} {name}")
    return found[0]


def provision_identity(nb, client, token):
    """Scoped NetBox identity for the reconciler. Custom fields and tags are data in gitops/netbox."""
    if (STATE / "poller-token").exists():
        return
    name = "inventory-reconciler"
    pw = identity.password(name)
    user = nb.one("users/users", username=name) or nb.api(
        "POST", "users/users", json={"username": name, "password": pw}
    )
    for label, models, actions, scope in [
        (
            "Read identity",
            [
                "dcim.device",
                "dcim.site",
                "dcim.devicerole",
                "dcim.devicetype",
                "ipam.ipaddress",
                "extras.tag",
            ],
            ["view"],
            None,
        ),
        ("Stage inventory", ["dcim.device"], ["add"], {"status": "inventory"}),
        (
            "Bind approved monitor",
            ["dcim.device"],
            ["change"],
            {"status": "active", "tags__slug": "solarwinds-approved"},
        ),
    ]:
        if not nb.one("users/permissions", name=label):
            nb.api(
                "POST",
                "users/permissions",
                json={
                    "name": label,
                    "object_types": models,
                    "actions": actions,
                    "users": [user["id"]],
                    "constraints": scope,
                    "enabled": True,
                },
            )
    _, value = token(client, name, pw)
    save(STATE / "poller-token", value)


def grant(policy, source):
    name = policy["source"]
    access = ["sources/" + name]
    if policy["mode"] == "apply" and policy["enroll"]:
        access.append("writers/" + name)
    vault_token = identity.admin_token()

    def put(path, body):
        return identity.vault(path, body, vault_token)

    put(
        "sys/policies/acl/awx-poller",
        {
            "policy": "\n".join(
                'path "netops/data/' + k + '" { capabilities = ["read"] }' for k in access
            )
        },
    )
    path = "auth/approle/role/awx-poller"
    put(path, {"token_policies": ["awx-poller"], "token_ttl": "2m", "token_max_ttl": "2m"})
    login = {
        "role_id": identity.vault(path + "/role-id", token=vault_token)["data"]["role_id"],
        "secret_id": put(path + "/secret-id", {})["data"]["secret_id"],
    }
    result = {
        "policy": policy,
        "url": source["url"],
        "login": login,
        "netbox": (STATE / "poller-token").read_text(),
    }
    for k in ("ca.crt", "client.crt", "client.key"):
        result[k] = (identity.BASE / "awx" / k).read_text()
    if source.get("ca_file"):
        result["source.crt"] = Path(source["ca_file"]).read_text()
    return json.dumps(result)


def control(action, path=None):
    statefile = STATE / "poller.json"
    ids = json.loads(statefile.read_text()) if statefile.exists() else {}
    with admin() as client:

        def api(method, resource, **opts):
            return call(client, method, API + resource + "/", **opts)

        want = expected()
        obj = lookup(api, "job_templates", NAME)
        summary = obj["summary_fields"]
        if (
            summary["project"]["name"] != want["project"]
            or summary["inventory"]["name"] != want["inventory"]
            or summary["execution_environment"]["name"] != want["execution_environment"]
            or obj["playbook"] != want["playbook"]
            or obj["allow_simultaneous"]
            or obj["ask_variables_on_launch"]
            or obj["survey_enabled"]
        ):
            raise ValueError("controller template drift")
        job = f"job_templates/{obj['id']}"
        ids["job"] = obj["id"]
        if action in ("run", "bind"):
            for _ in range(45):
                instances = api("GET", "instances")["results"]
                if any(
                    n["enabled"] and n["node_state"] == "ready" and n["capacity"] > 0 for n in instances
                ):
                    break
                time.sleep(2)
            else:
                raise RuntimeError("no ready AWX executor")
        if action == "run":
            if not ids.get("credential"):
                raise ValueError("configure a policy first")
            launched = api("POST", job + "/launch", json={})["job"]
            for _ in range(310):
                info = api("GET", f"jobs/{launched}")
                if info["status"] not in ("new", "waiting", "pending", "running"):
                    print("AWX", launched, info["status"], info["artifacts"])
                    if info["status"] != "successful":
                        raise RuntimeError("inspect AWX job")
                    return info["artifacts"]["reconciliation"]
                time.sleep(2)
            raise TimeoutError("AWX job timed out")
        if action not in ["bind", "pause"]:
            raise ValueError("expected bind, run or pause")
        if action == "pause":
            if ids.get("schedule"):
                api("PATCH", f"schedules/{ids['schedule']}", json={"enabled": False})
            return
        policy = load(Path(path))
        validate(policy)
        cfg = synchronize.configuration()
        source = cfg["sources"][policy["source"]]
        if source["kind"] != "solarwinds" or not source.get("enabled"):
            raise ValueError("approve the source before binding")
        if ids.get("source") and ids["source"] != policy["source"]:
            raise ValueError("single Orion authority per installation")
        actual = api("GET", job + "/credentials")["results"]
        if any(c["id"] != ids.get("credential") for c in actual):
            raise ValueError("unexpected job credential")
        if identity.CUSTODY.exists():
            identity.admin_token()
        # Invalid policy edits must not interrupt the last reviewed schedule.
        if ids.get("schedule"):
            api("PATCH", f"schedules/{ids['schedule']}", json={"enabled": False})
        inputs = {"binding": grant(policy, source)}
        if ids.get("credential"):
            api("PATCH", f"credentials/{ids['credential']}", json={"inputs": inputs})
        else:
            ids["credential"] = api(
                "POST",
                "credentials",
                json={
                    "inputs": inputs,
                    "credential_type": lookup(api, "credential_types", KIND)["id"],
                    "organization": api("GET", f"projects/{obj['project']}")["organization"],
                    "name": NAME,
                },
            )["id"]
            ids["source"] = policy["source"]
            save(statefile, ids)
        if not actual:
            api("POST", job + "/credentials", json={"id": ids["credential"]})
        start = datetime.now(UTC) + timedelta(minutes=cfg["interval_minutes"])
        schedule = {
            "name": NAME,
            "enabled": True,
            "rrule": f"DTSTART:{start:%Y%m%dT%H%M%SZ} RRULE:FREQ=MINUTELY;INTERVAL={cfg['interval_minutes']}",
        }
        if ids.get("schedule"):
            api("PATCH", f"schedules/{ids['schedule']}", json=schedule)
        else:
            ids["schedule"] = api("POST", job + "/schedules", json=schedule)["id"]
            save(statefile, ids)
        print("AWX schedule enabled:", ids["schedule"], policy["mode"])
