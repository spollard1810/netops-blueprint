"""One-time plumbing for the observed state and NetBox config views (automation/review-setup.sh). Safe to run again.

Gitea (NETOPS_GITEA, GITEA_TOKEN = site administrator):
  1. repository network/observed-state (private, initialized on main)
  2. Oxidized's write deploy key for it: state/oxidized/secrets/observed-key, and OBSERVED_REMOTE in compose.env
  3. read access for `netops-observer` (created with its token, state/foundation/admin/gitea-token-observed, by
     automation/review-setup.sh through the Gitea CLI) on that repository and on network/blueprint, nothing else;
     NetBox's data sources read with it
NetBox (NETBOX_INTERNAL, NETBOX_TOKEN), both read with that token:
  4. data source "Observed state" (network/observed-state: running configs, standard scope, facts)
  5. data source "Standards" (network/blueprint, main: standards/ configlets and contexts)
  6. NetBox user `gitea-sync`, allowed only to view and sync data sources, and one token for it
  7. a push webhook (branch main) on each of the two repositories that makes NetBox sync its data source
Sync on push, not on a NetBox timer: a recurring sync keeps the data source "queued" between runs, and the
compliance script (netbox-config-diff) refuses a data source that is not "completed".
The standard's templates, contexts and plugin settings are applied by automation/standards-objects.sh.
Nothing here writes a device, and no device credential is involved.
"""

import json
import os
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path

from tools.setup.services import settings

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"
OBSERVED = "network/observed-state"
BLUEPRINT = "network/blueprint"
READER = "netops-observer"
SYNC_USER = "gitea-sync"
SOURCES = {
    "Observed state": (
        OBSERVED,
        "Running configs (secrets stripped), standard scope and facts per switch",
    ),
    "Standards": (BLUEPRINT, "Configuration standard: standards/ configlets and contexts (main)"),
}
# NetBox reads every file of a source again for each switch it renders (docs/scale.md). Of the blueprint it needs standards/:
# without what lies in folders that begin with another letter, 50 files are left of 600.
IGNORE = {"Standards": "[!s]*/*\nuv.lock"}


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
                "description": "Configs per switch with secrets stripped, written by Oxidized (netops.observed).",
            },
        )
        print(f"created {OBSERVED}")


def deploy_key():
    key = STATE / "oxidized" / "secrets" / "observed-key"
    public = key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    keys = gitea("GET", f"/repos/{OBSERVED}/keys") or []
    if not any(k["key"].split()[:2] == public.split()[:2] for k in keys):
        for old in (k for k in keys if k["title"] == "oxidized"):  # the one this replaces
            gitea("DELETE", f"/repos/{OBSERVED}/keys/{old['id']}")
        gitea(
            "POST", f"/repos/{OBSERVED}/keys", {"title": "oxidized", "key": public, "read_only": False}
        )
        print("added the Oxidized deploy key (write) to", OBSERVED)
    if "\nOBSERVED_REMOTE=" not in "\n" + settings.path.read_text(encoding="utf-8"):  # empty: off
        remote = settings.get("BACKUP_REMOTE").rsplit("/", 2)[0]
        settings.set(OBSERVED_REMOTE=f"{remote}/{OBSERVED}.git")
        print("added OBSERVED_REMOTE to compose.env")


def reader_token():
    file = STATE / "foundation" / "admin" / "gitea-token-observed"
    if not file.is_file() or not file.read_text(encoding="utf-8").strip():
        raise SystemExit(
            f"{file.relative_to(ROOT)} missing: run automation/review-setup.sh, which creates it"
        )
    return file.read_text(encoding="utf-8").strip()


def reader_access():
    for repo in (OBSERVED, BLUEPRINT):
        gitea("PUT", f"/repos/{repo}/collaborators/{READER}", {"permission": "read"})
    print(f"{READER} may read {OBSERVED} and {BLUEPRINT}")


def data_sources(token):
    ids = {}
    for name, (repo, description) in SOURCES.items():
        body = {
            "name": name,
            "type": "git",
            "source_url": f"{os.environ['NETOPS_GITEA']}/{repo}.git",
            "sync_interval": None,
            "parameters": {"username": READER, "password": token, "branch": "main"},
            "description": description,
        }
        found = netbox("GET", "/core/data-sources/?name=" + urllib.request.quote(name))["results"]
        if name in IGNORE and not (found and found[0].get("ignore_rules")):  # rules of your own stay
            body["ignore_rules"] = IGNORE[name]
        source = (
            netbox("PATCH", f"/core/data-sources/{found[0]['id']}/", body)
            if found
            else netbox("POST", "/core/data-sources/", body)
        )
        ids[name] = source["id"]
        if not source["enabled"]:
            print(f"note: The NetBox data source {name!r} is switched off and stays off")
            continue
        netbox("POST", f"/core/data-sources/{source['id']}/sync/")
        print(f"data source {name!r} ready (id {source['id']}), sync queued")
    return ids


def sync_login():
    """The NetBox login the Gitea webhooks use: view and sync data sources, nothing else. A new token each run."""
    found = netbox("GET", f"/users/users/?username={SYNC_USER}")["results"]
    user = (
        found[0]
        if found
        else netbox(
            "POST", "/users/users/", {"username": SYNC_USER, "password": secrets.token_urlsafe(32)}
        )
    )
    grant = {
        "name": SYNC_USER,
        "object_types": ["core.datasource"],
        "actions": ["view", "sync"],
        "users": [user["id"]],
    }
    found = netbox("GET", f"/users/permissions/?name={SYNC_USER}")["results"]
    if found:
        netbox("PATCH", f"/users/permissions/{found[0]['id']}/", grant)
        if not found[0]["enabled"]:
            print(f"note: The NetBox permission {SYNC_USER!r} is switched off and stays off")
    else:
        netbox("POST", "/users/permissions/", grant)
    for old in netbox("GET", f"/users/tokens/?user_id={user['id']}")["results"]:
        netbox("DELETE", f"/users/tokens/{old['id']}/")
    new = netbox(
        "POST",
        "/users/tokens/",
        {
            "user": user["id"],
            "write_enabled": True,
            "description": "Gitea push webhooks: sync data sources",
        },
    )
    print(f"NetBox user {SYNC_USER} may view and sync data sources; new token issued")
    return f"Bearer nbt_{new['key']}.{new['token']}"


def webhooks(ids, auth):
    """One push webhook per repository: a merge to main makes NetBox sync that repository's data source."""
    prefix = os.environ["NETBOX_INTERNAL"].rstrip("/") + "/api/core/data-sources/"
    for name, (repo, _) in SOURCES.items():
        hooks = gitea("GET", f"/repos/{repo}/hooks") or []
        old = [hook for hook in hooks if hook["config"].get("url", "").startswith(prefix)]
        active = all(hook["active"] for hook in old)
        for hook in old:
            gitea("DELETE", f"/repos/{repo}/hooks/{hook['id']}")
        gitea(
            "POST",
            f"/repos/{repo}/hooks",
            {
                "type": "gitea",
                "active": active,
                "events": ["push"],
                "branch_filter": "main",
                "authorization_header": auth,
                "config": {
                    "url": f"{prefix}{ids[name]}/sync/",
                    "content_type": "json",
                    "http_method": "post",
                },
            },
        )
        if active:
            print(f"{repo}: a push to main syncs NetBox data source {name!r}")
        else:
            print(f"note: The webhook of {repo} in Gitea is switched off and stays off")


def main():
    repository()
    deploy_key()
    token = reader_token()
    reader_access()
    webhooks(data_sources(token), sync_login())
    return 0


if __name__ == "__main__":
    sys.exit(main())
