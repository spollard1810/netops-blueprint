"""NetBox groups, permissions and memberships for the intent workflow, as code.

`python -m tools.netbox_access plan | apply SHA256`, run by automation/netbox-access.sh. Environment as
tools/standards (NETBOX_INTERNAL, NETBOX_TOKEN with user and permission admin rights).
  * groups and permissions: gitops/netbox/access.yml (created or updated; never deleted). One of ours that is no longer in
    that file is taken from both groups; one somebody gave them in NetBox stays and is named
  * members: automation/access.yml, the one list of people. Each person's operator account is in netops-operators,
    the privileged account in netops-privileged, and nobody else is in either group (extra members are removed).
Accounts are looked up, never created. One that NetBox does not have yet (first Okta sign-in, or created by a NetBox
admin) is named (`missing: `) and holds up nobody else. A new group gets its permissions and members on the next plan,
once it exists. Other groups, rights given to somebody directly and superusers are not changed; superusers are named.
`plan` prints every API call and `Plan sha256: <digest>`; `apply` plans again and refuses unless it matches.
"""

import json
import sys
from pathlib import Path

import yaml

from tools import access
from tools.standards import _value, api, digest, ref, results

FILE = Path(__file__).resolve().parents[1] / "gitops" / "netbox" / "access.yml"
ROLE_GROUP = {"operator": "netops-operators", "privileged": "netops-privileged"}
OURS = "NetOps - "  # a permission named so came from FILE; without it there any more, it is taken away
PERMISSION_KEYS = {"name", "description", "actions", "object_types", "constraints"}


def load(path=FILE):
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    groups = doc.get("groups") if isinstance(doc, dict) else None
    if not isinstance(groups, dict) or set(groups) != set(ROLE_GROUP.values()):
        raise ValueError(f"groups must be exactly {sorted(ROLE_GROUP.values())}")
    seen = {}
    for name, spec in groups.items():
        for permission in spec["permissions"]:
            if set(permission) - PERMISSION_KEYS or not {"name", "actions", "object_types"} <= set(
                permission
            ):
                raise ValueError(
                    f"{name}: permission needs name, actions, object_types (and nothing unknown)"
                )
            previous = seen.setdefault(permission["name"], permission)
            if previous != permission:
                raise ValueError(
                    f"permission {permission['name']!r} is defined twice with different content"
                )
    return doc


def _permission_value(key, value):
    """A permission field as the plan writes it (API reads return groups as objects, lists in any order)."""
    if key in ("actions", "object_types"):
        return sorted(value or [])
    if key == "groups":
        return sorted(ref(group) for group in value or [])
    if key == "constraints":
        return value or None
    return value


def wanted_members(people):
    """{group name: {account lower-case}} from automation/access.yml."""
    members = {group: set() for group in ROLE_GROUP.values()}
    for roles in people["people"].values():
        for role, group in ROLE_GROUP.items():
            if role in roles:
                members[group].add(roles[role].lower())
    return members


def plan(doc, people, get=api):
    """[(method, path, body)] that make NetBox match, notes, and the listed accounts NetBox does not have."""
    calls, notes, group_ids = [], [], {}
    for name, spec in doc["groups"].items():
        body = {"name": name, "description": spec.get("description", "")}
        found = results(get, "users/groups", name=name)
        if not found:
            calls.append(("POST", "users/groups/", body))
            notes.append(f"group {name} is new: its permissions and members follow on the next plan")
            continue
        group_ids[name] = found[0]["id"]
        if found[0].get("description", "") != body["description"]:
            calls.append(
                ("PATCH", f"users/groups/{found[0]['id']}/", {"description": body["description"]})
            )

    permissions = {}
    for name, spec in doc["groups"].items():
        for permission in spec["permissions"]:
            entry = permissions.setdefault(permission["name"], {"spec": permission, "groups": []})
            entry["groups"].append(name)
    for name, entry in permissions.items():
        if any(group not in group_ids for group in entry["groups"]):
            continue
        spec = entry["spec"]
        body = {
            "name": name,
            "description": spec.get("description", ""),
            "enabled": True,
            "actions": sorted(spec["actions"]),
            "object_types": sorted(spec["object_types"]),
            "constraints": spec.get("constraints"),
            "groups": sorted(group_ids[group] for group in entry["groups"]),
        }
        found = results(get, "users/permissions", name=name)
        if not found:
            calls.append(("POST", "users/permissions/", body))
            continue
        current = found[0]
        changed = {
            key: value
            for key, value in body.items()
            if _permission_value(key, current.get(key)) != value
        }
        if changed:
            calls.append(("PATCH", f"users/permissions/{current['id']}/", changed))

    managed = set(group_ids.values())
    others = {
        row["id"]: row
        for gid in managed
        for row in results(get, "users/permissions", group_id=gid)
        if row["name"] not in permissions
    }
    for number, row in sorted(others.items()):
        groups = _permission_value("groups", row.get("groups"))
        if row["name"].startswith(OURS):
            keep = [gid for gid in groups if gid not in managed]
            calls.append(("PATCH", f"users/permissions/{number}/", {"groups": keep}))
        else:
            names = [name for name, gid in group_ids.items() if gid in groups]
            notes.append(
                f"the permission {row['name']!r} of {', '.join(names)} is not from gitops/netbox/access.yml. It stays"
            )

    missing = []
    members = wanted_members(people)
    users = {}
    for gid in managed:
        for user in results(get, "users/users", group_id=gid):
            users[user["username"].lower()] = user
    for account in sorted(set().union(*members.values())):
        if account not in users:
            found = results(get, "users/users", username__ie=account)
            if not found:
                missing.append(account)
                continue
            users[account] = found[0]
    for account, user in sorted(users.items()):
        current = sorted(_value(user.get("groups")) or [])
        keep = [gid for gid in current if gid not in managed]
        want = sorted(
            keep
            + [
                group_ids[g]
                for g, accounts in members.items()
                if account in accounts and g in group_ids
            ]
        )
        if want != current:
            calls.append(("PATCH", f"users/users/{user['id']}/", {"groups": want}))
    for user in results(get, "users/users", is_superuser="true", is_active="true"):
        if user["username"] != "admin":  # the setup's own
            notes.append(
                f"{user['username']} is a superuser in NetBox: no list limits what they may do"
            )
    return calls, notes, missing


def main(argv):
    if argv != ["plan"] and not (len(argv) == 2 and argv[0] == "apply"):
        raise SystemExit("usage: python -m tools.netbox_access plan | apply SHA256")
    try:
        calls, notes, missing = plan(load(), access.load())
    except ValueError as error:
        raise SystemExit(f"refused: {error}") from None
    for method, path, body in calls:
        print(f"{method} {path} {json.dumps(body, sort_keys=True)}")
    for line in [*access.without_account("NetBox", missing), *(f"note: {note}" for note in notes)]:
        print(line)
    if not calls:
        print("NetBox matches gitops/netbox/access.yml and automation/access.yml.")
        return 0
    if argv[0] == "plan":
        print(f"Plan sha256: {digest(calls)}")
        return 0
    if argv[1] != digest(calls):
        raise SystemExit("Plan changed since review; plan again.")
    for method, path, body in calls:
        api(method, path, body)
    print(f"Applied {len(calls)} change(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
