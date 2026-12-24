"""The configuration standard as native NetBox objects, from the files in standards/ (netops.standard says which).

`python -m tools.standards plan | apply SHA256`, run by automation/standards-objects.sh. Environment:
NETBOX_INTERNAL (base URL) and NETBOX_TOKEN (write token). Creates or updates, never deletes:
  * the config template (file from data source "Standards", auto-synced) and its assignment to each platform, and the one
    for the starting configuration of a new switch;
  * one netbox-config-diff platform setting per platform (driver; the observed side is already the standard's
    scope, standard/<device>.cfg, so nothing is excluded);
  * the config contexts: file from the data source, weight, assignment. Their content follows a merge by itself
    (deploy/compose/netbox/netops_netbox/compliance.py).
`plan` prints every API call and `Plan sha256: <digest>`; `apply` plans again and refuses unless the digest is the
reviewed one. Objects a declaration refers to that NetBox does not have yet (a platform before the first device
sync, a site) are reported and skipped.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from hashlib import sha256
from pathlib import Path

from netops import standard

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "Standards"
# Name, file, description. The platforms use the first; the second is rendered on request (docs/new-switch.md).
TEMPLATE = (
    "Configuration standard",
    "standards/root.j2",
    "Configuration standard (standards/, merged to main). Compared by netbox-config-diff.",
)
START = (
    "Starting configuration",
    "standards/start.j2",
    "Everything an empty switch needs (standards/, merged to main). Contacts no switch.",
)
ASSIGN = {"platforms": "dcim/platforms", "sites": "dcim/sites", "roles": "dcim/device-roles"}
# The dialect of netbox-config-diff's "patch" preview per platform; it knows no others we have.
DRIVERS = {"eos": "arista_eos", "ios": "cisco_iosxe", "nxos": "cisco_nxos"}
COMMAND = "show running-config"


def load(root=ROOT):
    contexts = standard.contexts(root)
    platforms = [slug for context in contexts for slug in context.get("platforms", [])]
    if unknown := set(platforms) - set(DRIVERS):
        raise ValueError(
            f"NetBox can compare only {', '.join(DRIVERS)}, not {', '.join(sorted(unknown))}"
        )
    return {"platforms": platforms, "contexts": contexts}


def api(method, path, body=None):
    token = os.environ["NETBOX_TOKEN"]
    request = urllib.request.Request(
        os.environ["NETBOX_INTERNAL"].rstrip("/") + "/api/" + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": ("Bearer " if token.startswith("nbt_") else "Token ") + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raise SystemExit(f"{method} {path}: HTTP {error.code} {error.read()[:500]!r}") from None


def results(get, path, **query):
    query["limit"] = 1000
    return get("GET", f"{path}/?{urllib.parse.urlencode(query, doseq=True)}")["results"]


def ref(value):
    return value["id"] if isinstance(value, dict) else value


def plan(doc, get=api):
    """[(method, path, body)] that make NetBox match `doc`, plus notes on what was skipped."""
    calls, notes = [], []
    source = results(get, "core/data-sources", name=SOURCE)
    if not source:
        raise ValueError(f'data source "{SOURCE}" missing: run automation/review-setup.sh first')
    sid = source[0]["id"]
    files = {f["path"]: f["id"] for f in results(get, "core/data-files", source_id=sid)}

    def file_id(path):
        if path not in files:
            raise ValueError(
                f'{path} is not synced in "{SOURCE}"; merge it to main and sync the data source'
            )
        return files[path]

    def upsert(path, current, body, placeholder=None):
        # NetBox's API requires content even when it comes from a data file; the file replaces it on save.
        if current is None:
            calls.append(("POST", f"{path}/", {**(placeholder or {}), **body}))
            return None
        changed = {k: v for k, v in body.items() if _value(current.get(k)) != v}
        if changed:
            calls.append(("PATCH", f"{path}/{current['id']}/", changed))
        return current["id"]

    def template(name, path, description):
        existing = results(get, "extras/config-templates", name=name)
        body = {
            "name": name,
            "data_source": sid,
            "data_file": file_id(path),
            "auto_sync_enabled": True,
            "description": description,
        }
        code = {"template_code": "{# synced from the data file #}"}
        return upsert("extras/config-templates", existing[0] if existing else None, body, code)

    tid = template(*TEMPLATE)
    template(*START)
    settings = {
        ref(row["platform"]): row for row in results(get, "plugins/config-diff/platform-settings")
    }
    for slug in sorted(doc["platforms"]):
        found = results(get, "dcim/platforms", slug=slug)
        if not found:
            notes.append(f"platform {slug} not in NetBox yet (first device sync creates it); skipped")
            continue
        pid = found[0]["id"]
        if tid is None:
            notes.append(f"platform {slug}: assign the template on the next plan, after it exists")
        elif ref(found[0].get("config_template")) != tid:
            calls.append(("PATCH", f"dcim/platforms/{pid}/", {"config_template": tid}))
        setting = {
            "platform": pid,
            "driver": DRIVERS[slug],
            "command": COMMAND,
            "exclude_regex": "",
            "description": "Standard vs. observed standard/<device>.cfg (read-only, no device login)",
        }
        upsert("plugins/config-diff/platform-settings", settings.get(pid), setting)
    for context in doc["contexts"]:
        body = {
            "name": context["name"],
            "weight": context["weight"],
            "data_source": sid,
            "data_file": file_id(context["file"]),
        }
        skipped = False
        for key, path in ASSIGN.items():
            ids = []
            for slug in context.get(key, []):
                found = results(get, path, slug=slug)
                if not found:
                    notes.append(f"{context['name']}: {key} {slug} not in NetBox; context skipped")
                    skipped = True
                    break
                ids.append(found[0]["id"])
            if key in context:
                body[key] = sorted(ids)
        if skipped:
            continue
        existing = results(get, "extras/config-contexts", name=context["name"])
        upsert(
            "extras/config-contexts",
            existing[0] if existing else None,
            body,
            {"data": {"pending": "synced from the data file"}},
        )
    declared = {context["name"] for context in doc["contexts"]}
    for row in results(get, "extras/config-contexts", data_source_id=sid):
        if row["name"] not in declared:
            notes.append(f"{row['name']}: its file is gone; delete this config context in NetBox")
    return calls, notes


def _value(current):
    """An API value in the shape a write takes: nested objects as IDs, lists of objects as sorted IDs."""
    if isinstance(current, dict):
        return current.get("id", current.get("value"))
    if isinstance(current, list):
        return sorted(ref(item) for item in current)
    return current


def digest(calls):
    target = os.environ["NETBOX_INTERNAL"].rstrip("/")
    return sha256(json.dumps([target, calls], sort_keys=True).encode()).hexdigest()


def main(argv):
    if argv != ["plan"] and not (len(argv) == 2 and argv[0] == "apply"):
        raise SystemExit("usage: python -m tools.standards plan | apply SHA256")
    calls, notes = plan(load())
    for method, path, body in calls:
        print(f"{method} {path} {json.dumps(body, sort_keys=True)}")
    for note in notes:
        print("note:", note)
    if not calls:
        print("NetBox matches standards/.")
        return 0
    if argv[0] == "plan":
        print(f"Plan sha256: {digest(calls)}")
        return 0
    if argv[1] != digest(calls):
        raise SystemExit("Plan changed since review; plan again.")
    for method, path, body in calls:
        api(method, path, body)
    print(
        f"Applied {len(calls)} change(s). Plan again: a new template is assigned to platforms on the next run."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
