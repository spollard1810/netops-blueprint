"""Fresh-instance setup. Never run with a user-supplied application URL."""

import os
import subprocess
from pathlib import Path

import requests

from netops import camera_sync, change, diagnostics, intent_netbox, portmap
from netops.netbox import NetBox
from netops_inventory import setup
from netops_inventory.model import load

from .identity import STATE, password, save


def dc(*args, data=None, env=None):
    manifest = "offline" if Path("offline").exists() else "compose"
    command = [
        "docker",
        "compose",
        "--env-file",
        "state/foundation/compose.env",
        "-f",
        f"deploy/compose/{manifest}.yaml",
        "exec",
    ]
    if data is not None:
        # Term::UI requires a TTY. Only the fixed Netdisco wizard uses this path.
        import shlex

        command = ["script", "-qefc", shlex.join([*command, *args]), "/dev/null"]
    else:
        command.extend(["-T", *args])
    return subprocess.run(
        command,
        check=True,
        input=data,
        text=True,
        env=env,
        capture_output=True,
        timeout=120,
    ).stdout


def users():
    if not (STATE / "gitea.password").exists():
        result = dc(
            "--user",
            "git",
            "gitea",
            "gitea",
            "admin",
            "user",
            "create",
            "--username",
            "bootstrap",
            "--email",
            "bootstrap@example.invalid",
            "--admin",
            "--random-password",
            "--random-password-length",
            "32",
            "--must-change-password=false",
        )
        generated = next(
            line.removeprefix("generated random password is '").removesuffix("'")
            for line in result.splitlines()
            if line.startswith("generated random password is '") and line.endswith("'")
        )
        save(STATE / "gitea.password", generated)
    if not (STATE / "netbox-user").exists():
        env = dict(os.environ, DJANGO_SUPERUSER_PASSWORD=password("netbox"))
        dc(
            "-e",
            "DJANGO_SUPERUSER_PASSWORD",
            "netbox",
            "/opt/netbox/venv/bin/python",
            "/opt/netbox/netbox/manage.py",
            "createsuperuser",
            "--noinput",
            "--username",
            "bootstrap",
            "--email",
            "bootstrap@example.invalid",
            env=env,
        )
        (STATE / "netbox-user").touch()
    if not (STATE / "netdisco-user").exists():
        text = dc(
            "nd-backend",
            "/home/netdisco/bin/netdisco-deploy",
            data="y\ny\nbootstrap\n" + password("netdisco") + "\nn\nn\n",
        )
        if "New user created." not in text:
            raise RuntimeError("Netdisco did not confirm initial administrator")
        (STATE / "netdisco-user").touch()


def call(session, method, url, **params):
    result = session.request(method, url, **params, timeout=30, allow_redirects=False)
    if not 200 <= result.status_code < 300:
        raise RuntimeError(f"{method} {url} HTTP {result.status_code}")
    if result.content:
        return result.json()


def gitea():
    with requests.Session() as client:
        client.trust_env = False
        client.auth = ("bootstrap", password("gitea"))
        api = "http://127.0.0.1:3000/api/v1/"
        existing = call(client, "GET", api + "user/repos")
        for name in ["blueprint", "config-archive"]:
            if not any(r["full_name"] == "bootstrap/" + name for r in existing):
                call(
                    client,
                    "POST",
                    api + "user/repos",
                    json={"private": True, "auto_init": True, "default_branch": "main", "name": name},
                )


def controller():
    with requests.Session() as client:
        client.trust_env = False
        client.auth = ("admin", password("awx"))

        def ensure(path, name, **fields):
            url = "http://127.0.0.1:18084/api/v2/" + path + "/"
            items = call(client, "GET", url, params={"name": name})["results"]
            if len(items) > 1:
                raise ValueError("ambiguous AWX name")
            if items:
                return items[0]["id"]
            return call(client, "POST", url, json={"name": name, **fields})["id"]

        org = ensure("organizations", "Network Operations")
        inventory = ensure("inventories", "Approved devices", organization=org)
        for team in ["Readers", "Engineers", "Approvers"]:
            ensure("teams", team, organization=org)
        for item in setup.credential_types():
            ensure("credential_types", **item)
        from . import poller

        poller.install(ensure, org, inventory)


def netbox():
    api_url = "http://127.0.0.1:8081/api/"

    def token(client, user, pw):
        data = call(
            client,
            "POST",
            api_url + "users/tokens/provision/",
            json={"username": user, "password": pw, "write_enabled": True, "version": 2},
        )
        return data["id"], f"Bearer nbt_{data['key']}.{data['token']}"

    with requests.Session() as client:
        client.trust_env = False
        token_id, auth = token(client, "bootstrap", password("netbox"))

        class Local(NetBox):
            def __init__(self):
                self.url = api_url

            def api(self, method, path, **params):
                return call(
                    client, method, self.url + path + "/", headers={"Authorization": auth}, **params
                )

        nb = Local()
        try:
            fields = {"url": api_url, "fields": camera_sync.schema(nb)}
            camera_sync.publish(nb, fields, change.digest(fields))
            compliance = intent_netbox.definitions(nb)
            intent_netbox.apply(nb, compliance, change.digest(compliance))
            ports = portmap.schema(nb)
            portmap.publish(nb, ports, change.digest(ports))
            cfg = diagnostics.profile(load(Path("inventory/diagnostics.yml")))
            plan = diagnostics.plan(nb, cfg, "views")
            diagnostics.apply(nb, plan, change.digest(plan))
            from . import poller

            poller.schema(nb, client, token)
            for slug in ["netdisco-approved", "mac-notify-approved", "solarwinds-approved"]:
                if not nb.one("extras/tags", slug=slug):
                    nb.api("POST", "extras/tags", json={"slug": slug, "name": slug})
            if not (STATE / "netbox-reader.json").exists():
                title = "Network inventory · review only"
                source = nb.one("core/data-sources", name=title) or nb.api(
                    "POST",
                    "core/data-sources",
                    json={
                        "name": title,
                        "type": "local",
                        "source_url": "file:///srv/observations",
                        "description": "Source snapshots, not approved device inventory. Inspect checked UTC before use.",
                    },
                )
                if source["source_url"] != "file:///srv/observations":
                    raise ValueError("conflicting inventory source")
                username = "feed-publisher"
                pw = password("publisher")
                user = nb.one("users/users", username=username) or nb.api(
                    "POST", "users/users", json={"username": username, "password": pw}
                )
                perm = "Synchronize approved input directory"
                body = {
                    "name": perm,
                    "object_types": ["core.datasource"],
                    "actions": ["view", "sync"],
                    "users": [user["id"]],
                    "constraints": {"id": source["id"]},
                    "enabled": True,
                }
                if not nb.one("users/permissions", name=perm):
                    nb.api("POST", "users/permissions", json=body)
                _, reader = token(client, username, pw)
                save(STATE / "netbox-reader.json", {"id": source["id"], "auth": reader})
        finally:
            nb.api("DELETE", f"users/tokens/{token_id}")


def initialize(cfg):
    for stage in [users, gitea, netbox] + ([controller] if cfg["controllers"] else []):
        flag = STATE / ("configured-" + stage.__name__)
        if not flag.exists():
            print("Initializing", stage.__name__, flush=True)
            stage()
            flag.touch()
