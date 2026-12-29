"""The configuration standard as native NetBox objects, from the files in standards/ (netops_inventory.contexts).

`python -m tools.standards plan | apply SHA256`, run by automation/standards-objects.sh. Environment:
NETBOX_INTERNAL (base URL) and NETBOX_TOKEN (write token). Creates or updates, never deletes:
  * each platform that has a file in standards/platforms/, before the import finds its first switch, so that the standard is
    in force from then on;
  * the config template (file from data source "Standards", auto-synced) and its assignment to each platform that has
    none, and those for the starting configuration of a new switch and for connecting one in use;
  * one netbox-config-diff platform setting per platform (driver; the observed side is already the standard's
    scope, standard/<device>.cfg, so nothing is excluded);
  * the config context profile "Configuration standard" from standards/schema.yml: NetBox refuses values that do not
    fit it;
  * the config contexts: file from the data source, weight, assignment, profile. Their content follows a merge by itself
    (deploy/compose/netbox/netops_netbox/compliance.py). What somebody changed on them in NetBox gets the reviewed
    value again; one without a file here is switched off.
`plan` prints every API call and `Plan sha256: <digest>`; `apply` plans again and refuses unless the digest is the
reviewed one. Some things can only be made after others: plan and apply until nothing is planned, as the setup does. A
site, role or model that NetBox does not have yet is reported and skipped. So is everything else in NetBox that has a
say in the values of a switch, and that these files know nothing of: it is somebody's, and stays.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from hashlib import sha256
from pathlib import Path

from netops import sections
from netops.standard import DRIVERS
from netops_inventory import contexts

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "Standards"
# Name, file, description. The platforms use the first; the others are rendered on request.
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
CONNECT = (
    "Connect a switch",
    "standards/connect.j2",
    "Lines that let this platform read a switch in use (standards/, merged to main). Contacts no switch.",
)
PROFILE = "Configuration standard"
ASSIGN = {
    "platforms": "dcim/platforms",
    "device_types": "dcim/device-types",
    "sites": "dcim/sites",
    "roles": "dcim/device-roles",
}
# What else NetBox can assign a config context to. Ours never are.
UNASSIGNED = (
    *("regions", "site_groups", "locations", "tenant_groups", "tenants", "tags"),
    *("cluster_types", "cluster_groups", "clusters"),
)
OURS = re.compile(r"Standard - (?:global|(?:platform|model|site|role) \S+)")
COMMAND = "show running-config"


def load(root=ROOT):
    """The files to bring into NetBox. None of them, when one does not fit."""
    files = contexts.Contexts(root)
    if lacks := files.lacks():
        raise contexts.Invalid(lacks)
    platforms = [slug for entry in files.entries for slug in entry.get("platforms", [])]
    if unknown := set(platforms) - set(DRIVERS):
        raise ValueError(
            f"NetBox can compare only {', '.join(DRIVERS)}, not {', '.join(sorted(unknown))}"
        )
    return {"platforms": platforms, "contexts": files.entries, "files": files}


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
    rows = []
    while True:
        part = urllib.parse.urlencode(query | {"limit": 1000, "offset": len(rows)}, doseq=True)
        page = get("GET", f"{path}/?{part}")
        rows += page["results"]
        if not page["next"]:
            return rows


def ref(value):
    return value["id"] if isinstance(value, dict) else value


def plan(doc, get=api):
    """[(method, path, body)] that make NetBox match `doc`, plus notes on what was skipped and what else counts."""
    calls, notes, unread, present = [], [], set(), []
    source = results(get, "core/data-sources", name=SOURCE)
    if not source:
        raise ValueError(f'data source "{SOURCE}" missing: run automation/review-setup.sh first')
    sid = source[0]["id"]
    files = {row["path"]: row for row in results(get, "core/data-files", source_id=sid)}

    def file_id(path):
        if path not in files:
            raise ValueError(
                f'{path} is not synced in "{SOURCE}"; merge it to main and sync the data source'
            )
        return files[path]["id"]

    def fresh(path):
        """Whether NetBox has read this version of a file. It reads them after every merge."""
        here = sha256((doc["files"].root / path).read_bytes()).hexdigest()
        if path not in files or files[path]["hash"] != here:
            unread.add(path)
        return path not in unread

    def upsert(path, current, body, placeholder=None, again=False):
        """`again`: name the file even if it is named already, because then NetBox takes its content again."""
        # NetBox's API requires content even when it comes from a data file; the file replaces it on save.
        if current is None:
            body = {key: value for key, value in body.items() if value != []}
            calls.append(("POST", f"{path}/", {**(placeholder or {}), **body}))
            return None
        changed = {
            k: v for k, v in body.items() if _value(current.get(k)) != v or (again and k == "data_file")
        }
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
    template(*CONNECT)
    settings = {
        ref(row["platform"]): row for row in results(get, "plugins/config-diff/platform-settings")
    }
    for slug in sorted(doc["platforms"]):
        found = results(get, "dcim/platforms", slug=slug)
        if not found:
            # As the import makes it (netops/onboarding.py): whichever comes second finds it.
            calls.append(("POST", "dcim/platforms/", {"name": slug, "slug": slug}))
            continue
        pid = found[0]["id"]
        present.append(slug)
        own = found[0].get("config_template")
        if tid is not None and not own:
            calls.append(("PATCH", f"dcim/platforms/{pid}/", {"config_template": tid}))
        elif tid is not None and ref(own) != tid:
            notes.append(_own_template(f"the platform {found[0]['name']}", own))
        setting = {
            "platform": pid,
            "driver": DRIVERS[slug],
            "command": COMMAND,
            "exclude_regex": "",
            "description": "Standard vs. observed standard/<device>.cfg (read-only, no device login)",
        }
        upsert("plugins/config-diff/platform-settings", settings.get(pid), setting)
    profile = {}
    if contexts.SCHEMA in files:
        found = results(get, "extras/config-context-profiles", name=PROFILE)
        row = found[0] if found else None
        body = {
            "name": PROFILE,
            "data_source": sid,
            "data_file": file_id(contexts.SCHEMA),
            "description": "Which values the configuration standard has (standards/schema.yml, merged to main).",
        }
        again = row and row["schema"] != doc["files"].schema and fresh(contexts.SCHEMA)
        known = upsert("extras/config-context-profiles", row, body, again=again)
        profile = {"profile": known or {"name": PROFILE}}  # by name: the call before this one makes it
    else:
        fresh(contexts.SCHEMA)

    def switch_off(row, why):
        if row and row["is_active"]:
            # Without the profile, which its old values need not fit any more.
            off = {"is_active": False, "profile": None}
            calls.append(("PATCH", f"extras/config-contexts/{row['id']}/", off))
            notes.append(f"{row['name']}: switched off, because {why}")

    rows = {row["name"]: row for row in results(get, "extras/config-contexts")}
    for entry in doc["contexts"]:
        name, row = entry["name"], rows.pop(entry["name"], None)
        ids = {
            kind: sorted(
                item["id"] for slug in entry.get(kind, []) for item in results(get, path, slug=slug)
            )
            for kind, path in ASSIGN.items()
        }
        if any(kind in entry and not ids[kind] for kind in ASSIGN):
            if "platforms" not in entry:
                notes.append(f"{name}: not in NetBox, so {entry['file']} counts for no switch")
            switch_off(row, "assigned to nothing it would count for every switch")
            continue
        body = {
            "name": name,
            "weight": entry["weight"],
            "is_active": True,
            "data_source": sid,
            "data_file": file_id(entry["file"]),
        }
        changed = doc["files"].changed(entry, row["data"]) if row else []
        again = changed and fresh(entry["file"])
        if again:
            notes += [
                f"{name} does not have the values of its file and takes them again. {text}"
                for text in changed
            ]
        upsert(
            "extras/config-contexts",
            row,
            body | profile | ids | dict.fromkeys(UNASSIGNED, []),
            {"data": {"pending": "synced from the data file"}},
            again=again,
        )
    others = []
    for row in rows.values():
        if OURS.fullmatch(row["name"]) or ref(row["data_source"]) == sid:
            switch_off(row, "no file in standards/ stands for it (any more)")
        elif row["is_active"]:
            others.append(row)
    notes += _outside(get, doc["files"].names, others, present, tid)
    if unread:
        notes.append(
            f"NetBox has not read this version of {', '.join(sorted(unread))} yet. It does after every merge: plan again then"
        )
    return calls, notes


def _outside(get, names, others, platforms, template):
    """[what else in NetBox has a say in the values of a switch]: the plan leaves it alone, and a person should know.
    `others`: config contexts that are not from these files."""

    def ours(data):
        return ", ".join(sorted(data.keys() & names)) if isinstance(data, dict) else ""

    notes = [
        f"the config context {row['name']} (weight {row['weight']}) is not from standards/ and sets {found}"
        for row in others
        if (found := ours(row["data"]))
    ]
    if not platforms:
        return notes
    query = {"platform": sorted(platforms), "fields": "name,local_context_data,config_template"}
    for row in results(get, "dcim/devices", **query, local_context_data="true"):
        if found := ours(row["local_context_data"]):
            notes.append(
                f"{row['name']} has config context data of its own in NetBox, which counts more than standards/ and sets {found}"
            )
    rows = results(get, "extras/config-templates", fields="id,name")
    if templates := [row["id"] for row in rows if row["id"] != template]:
        for what, path, of in (("", "dcim/devices", query), ("the role ", "dcim/device-roles", {})):
            for row in results(get, path, **of, config_template_id=templates):
                notes.append(_own_template(what + row["name"], row["config_template"]))
    return notes


def _own_template(who, template):
    return (
        f"{who} has a config template of its own in NetBox, {template['name']}, instead of the standard"
    )


def examples(doc):
    """[what still has a value from the examples]. The list of those values is the one that keeps them off the switches."""
    names = dict.fromkeys(
        line.partition(":")[0]
        for slug in doc["platforms"]
        for line in contexts.explain(doc["files"].merged(slug, None))
        if sections.PLACEHOLDER.search(line)
    )
    return names and [
        f"the standard still has values from its examples: {', '.join(names)}. Every switch differs from them, and none gets "
        "them. Put yours into standards/contexts/ (docs/standards.md)"
    ]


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
    try:
        doc = load()
        calls, notes = plan(doc)
    except ValueError as error:
        problems = getattr(error, "problems", [str(error)])
        raise SystemExit("\n".join(["refused, NetBox stays as it is:", *problems])) from None
    for method, path, body in calls:
        print(f"{method} {path} {json.dumps(body, sort_keys=True)}")
    notes += examples(doc)
    for note in notes:
        print("note:", note)
    if not calls:
        print("Nothing to change." if notes else "NetBox matches standards/.")
        return 0
    if argv[0] == "plan":
        print(f"Plan sha256: {digest(calls)}")
        return 0
    if argv[1] != digest(calls):
        raise SystemExit("Plan changed since review; plan again.")
    for method, path, body in calls:
        api(method, path, body)
    print(f"Applied {len(calls)} change(s). Plan again: some things can only be made after others.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
