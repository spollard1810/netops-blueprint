"""One-time plumbing for change review and NetBox config diff (automation/review-setup.sh). Safe to run again.

Gitea (NETOPS_GITEA, GITEA_TOKEN = site administrator):
  1. repository network/observed-state (private, initialized on main)
  2. Oxidized's write deploy key for it: state/oxidized/secrets/observed-key, and OBSERVED_REMOTE in compose.env
  3. reader account `netops-observer` (read on that repository only) and its token,
     state/foundation/admin/gitea-token-observed
  4. Actions secret OBSERVED_READ_TOKEN on network/blueprint (the change-review workflow clones with it)
NetBox (NETBOX_INTERNAL, NETBOX_TOKEN):
  5. data source "Observed state" (git, the repository above, read with that token, synced hourly)
  6. netbox-config-diff platform settings from gitops/config-diff/platforms.yml (one per NetBox platform slug)
Nothing here writes a device, and no device credential is involved.
"""

import base64
import json
import os
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"
OBSERVED = "network/observed-state"
BLUEPRINT = "network/blueprint"
READER = "netops-observer"
SOURCE = "Observed state"
SETTINGS = ROOT / "gitops" / "config-diff" / "platforms.yml"


def call(base, auth, method, path, body=None):
    request = urllib.request.Request(
        base.rstrip("/") + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": auth,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        if error.code == 404 and method == "GET":
            return None
        raise SystemExit(f"{method} {path}: HTTP {error.code} {error.read()[:300]!r}") from None


def gitea(method, path, body=None, auth=None):
    return call(
        os.environ["NETOPS_GITEA"] + "/api/v1",
        auth or "token " + os.environ["GITEA_TOKEN"],
        method,
        path,
        body,
    )


def netbox(method, path, body=None):
    token = os.environ["NETBOX_TOKEN"]
    auth = ("Bearer " if token.startswith("nbt_") else "Token ") + token
    return call(os.environ["NETBOX_INTERNAL"] + "/api", auth, method, path, body)


def private_file(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def repository():
    if gitea("GET", f"/repos/{OBSERVED}") is None:
        owner, name = OBSERVED.split("/")
        gitea(
            "POST",
            f"/orgs/{owner}/repos",
            {
                "name": name,
                "private": True,
                "auto_init": True,
                "default_branch": "main",
                "description": "Managed lines per switch, written by Oxidized (netops.observed). Read-only for people.",
            },
        )
        print(f"created {OBSERVED}")


def deploy_key():
    key = STATE / "oxidized" / "secrets" / "observed-key"
    if not key.exists():
        key.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "oxidized-observed", "-f", str(key)],
            check=True,
        )
        print(f"created {key.relative_to(ROOT)}")
    public = key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    keys = gitea("GET", f"/repos/{OBSERVED}/keys") or []
    if not any(k["key"].split()[:2] == public.split()[:2] for k in keys):
        gitea(
            "POST", f"/repos/{OBSERVED}/keys", {"title": "oxidized", "key": public, "read_only": False}
        )
        print("added the Oxidized deploy key (write) to", OBSERVED)
    env = STATE / "foundation" / "compose.env"
    settings = env.read_text(encoding="utf-8")
    if "\nOBSERVED_REMOTE=" not in "\n" + settings:
        remote = settings.split("BACKUP_REMOTE=", 1)[1].splitlines()[0].rsplit("/", 2)[0]
        env.write_text(
            settings.rstrip("\n") + f"\nOBSERVED_REMOTE={remote}/{OBSERVED}.git\n", encoding="utf-8"
        )
        print("added OBSERVED_REMOTE to compose.env")


def reader_token():
    file = STATE / "foundation" / "admin" / "gitea-token-observed"
    if file.exists():
        return file.read_text(encoding="utf-8").strip()
    password = secrets.token_urlsafe(32)
    if gitea("GET", f"/users/{READER}") is None:
        gitea(
            "POST",
            "/admin/users",
            {
                "username": READER,
                "email": f"{READER}@localhost",
                "password": password,
                "must_change_password": False,
                "visibility": "private",
            },
        )
    else:
        gitea("PATCH", f"/admin/users/{READER}", {"password": password, "must_change_password": False})
    gitea("PUT", f"/repos/{OBSERVED}/collaborators/{READER}", {"permission": "read"})
    basic = "Basic " + base64.b64encode(f"{READER}:{password}".encode()).decode()
    name = "observed-read-" + secrets.token_hex(4)
    token = gitea(
        "POST", f"/users/{READER}/tokens", {"name": name, "scopes": ["read:repository"]}, basic
    )
    private_file(file, token["sha1"] + "\n")
    print(f"created {READER} (read on {OBSERVED}) and saved its token to {file.relative_to(ROOT)}")
    return token["sha1"]


def actions_secret(token):
    gitea("PUT", f"/repos/{BLUEPRINT}/actions/secrets/OBSERVED_READ_TOKEN", {"data": token})
    print(f"set Actions secret OBSERVED_READ_TOKEN on {BLUEPRINT}")


def data_source(token):
    body = {
        "name": SOURCE,
        "type": "git",
        "source_url": f"{os.environ['NETOPS_GITEA']}/{OBSERVED}.git",
        "enabled": True,
        "sync_interval": 60,
        "parameters": {"username": READER, "password": token, "branch": "main"},
        "description": "Managed lines per switch (netops.observed). Actual side of netbox-config-diff.",
    }
    found = netbox("GET", "/core/data-sources/?name=" + urllib.request.quote(SOURCE))["results"]
    source = (
        netbox("PATCH", f"/core/data-sources/{found[0]['id']}/", body)
        if found
        else netbox("POST", "/core/data-sources/", body)
    )
    netbox("POST", f"/core/data-sources/{source['id']}/sync/")
    print(f"data source {SOURCE!r} ready (id {source['id']}), sync queued")


def platform_settings():
    wanted = yaml.safe_load(SETTINGS.read_text(encoding="utf-8"))
    existing = {
        row["platform"]["id"]: row
        for row in netbox("GET", "/plugins/config-diff/platform-settings/?limit=1000")["results"]
    }
    for slug, setting in wanted.items():
        platform = netbox("GET", f"/dcim/platforms/?slug={slug}")["results"]
        if not platform:
            print(f"platform {slug} not in NetBox yet; skipped")
            continue
        body = {"platform": platform[0]["id"], **setting}
        row = existing.get(platform[0]["id"])
        if row is None:
            netbox("POST", "/plugins/config-diff/platform-settings/", body)
            print(f"platform setting for {slug} created")
        elif any(row.get(k) != v for k, v in setting.items()):
            netbox("PATCH", f"/plugins/config-diff/platform-settings/{row['id']}/", body)
            print(f"platform setting for {slug} updated")


def main():
    repository()
    deploy_key()
    token = reader_token()
    actions_secret(token)
    data_source(token)
    platform_settings()
    return 0


if __name__ == "__main__":
    sys.exit(main())
