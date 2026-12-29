"""Gitea branch protection as code: gitops/gitea/branches.yml, and the two teams people are put in (TEAMS).

`python -m tools.gitea plan | apply SHA256`, run by automation/gitea-objects.sh. Environment: NETOPS_GITEA (base
URL) and GITEA_TOKEN (a site administrator's token). `plan` prints every API call needed to make Gitea match the
file and `Plan sha256: <digest>`; `apply` plans again and refuses unless the digest is the reviewed one. A field
the file does not list is left as Gitea has it; a rule Gitea has and the file does not list is reported, never
deleted. A protection that is stricter in Gitea than in the file is kept and reported; loosening one is done in Gitea.
Who may approve is not in the file: those are the people in automation/access.yml (`approvers`).
"""

import json
import os
import sys
import urllib.error
import urllib.request
from hashlib import sha256
from pathlib import Path

import yaml

from tools import access

FILE = Path(__file__).resolve().parents[1] / "gitops" / "gitea" / "branches.yml"
FIELDS = {
    "enable_push": bool,
    "enable_push_whitelist": bool,
    "push_whitelist_usernames": list,
    "push_whitelist_deploy_keys": bool,
    "enable_merge_whitelist": bool,
    "merge_whitelist_usernames": list,
    "enable_approvals_whitelist": bool,
    "enable_bypass_allowlist": bool,
    "enable_status_check": bool,
    "status_check_contexts": list,
    "required_approvals": int,
    "dismiss_stale_approvals": bool,
    "block_on_rejected_reviews": bool,
    "block_on_outdated_branch": bool,
    "require_signed_commits": bool,
    "ignore_stale_approvals": bool,
    "block_admin_merge_override": bool,
}
FLOWS = "network/flows"  # only there once `sh setup.sh flows` made it
# What main of these may hold only after somebody other than the author approved it.
REVIEWED = ("network/blueprint", "network/settings", FLOWS)
# Made when they are missing, without members. One that is there is an administrator's: it is never changed.
TEAMS = {
    "reviewers": {
        "description": "Propose and approve settings and new versions",
        "permission": "write",  # for the whole repository: rights by unit do not count for approvers() below
        "repositories": ["blueprint", "settings"],
    },
    "readers": {
        "description": "Look at settings and configurations",
        "units_map": dict.fromkeys(("repo.code", "repo.pulls", "repo.actions"), "read"),
        "repositories": ["blueprint", "config-archive", "observed-state", "settings"],
    },
}
STRICTER_WHEN_ON = (
    "enable_push_whitelist",
    "enable_merge_whitelist",
    "enable_status_check",
    "dismiss_stale_approvals",
    "block_on_rejected_reviews",
    "block_on_outdated_branch",
    "require_signed_commits",
    "ignore_stale_approvals",
    "block_admin_merge_override",
)


def load(path=FILE):
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("branches.yml maps owner/repository to branches")
    for repo, branches in doc.items():
        if repo.count("/") != 1 or not isinstance(branches, dict):
            raise ValueError(f"{repo}: expected owner/repository with a mapping of branches")
        for branch, fields in branches.items():
            for key, value in fields.items():
                if key not in FIELDS or type(value) is not FIELDS[key]:
                    raise ValueError(f"{repo} {branch}: unsupported field or type {key}")
            if repo in REVIEWED and branch == "main" and fields.get("required_approvals", 0) < 1:
                raise ValueError(f"{repo} {branch}: required_approvals must be at least 1")
    return doc


def api(method, path, body=None):
    request = urllib.request.Request(
        os.environ["NETOPS_GITEA"].rstrip("/") + "/api/v1" + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "token " + os.environ["GITEA_TOKEN"],
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def _found(get, path):
    """The answer, or None when Gitea does not have it."""
    try:
        return get("GET", path)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def _writers(repo, get):
    """Accounts that may write there as members of a team. What Gitea answers for one account leaves out whoever joined the
    team after it got the repository."""
    names = set()
    for team in get("GET", f"/repos/{repo}/teams"):
        rights = (team["permission"], (team.get("units_map") or {}).get("repo.code"))
        if not {"write", "admin", "owner"} & set(rights):
            continue
        page = 1
        while rows := get("GET", f"/teams/{team['id']}/members?limit=50&page={page}"):
            names |= {row["login"].lower() for row in rows}
            page += 1
    return names


def approvers(doc, people, get=api):
    """Names those who may approve where `doc` has `enable_approvals_whitelist`: the people in automation/access.yml, with
    each account that may write to the repository. A service account that may write is not among them. Returns notes.

    Of fewer than two people one would wait for ever for somebody else's approval. Until there are two, who approves stays
    as Gitea has it: everybody who may write, or whom an administrator chose there."""
    notes = []
    for repo, branches in doc.items():
        for branch, fields in branches.items():
            if not fields.get("enable_approvals_whitelist"):
                continue
            names, writers = {}, _writers(repo, get)  # Gitea's name of an account: whose it is
            for person, accounts in people.items():
                for account in accounts.values():
                    # Of an Okta name Gitea keeps what is before the @.
                    name = account.split("@")[0]
                    found = _found(get, f"/repos/{repo}/collaborators/{name}/permission")
                    if found and (
                        found["permission"] in ("write", "admin", "owner") or name.lower() in writers
                    ):
                        names[found["user"]["login"]] = person
            able = set(names.values())
            if len(able) < 2:
                del fields["enable_approvals_whitelist"]
                notes.append(
                    f"{repo} {branch}: fewer than two people in automation/access.yml may write there, so who "
                    "approves stays as Gitea has it (Settings > Branches)"
                )
                continue
            fields["approvals_whitelist_username"] = sorted(names)
            if others := sorted(people.keys() - able):
                notes.append(
                    f"{repo} {branch}: cannot approve, no account in Gitea that may write there: {', '.join(others)}"
                )
    return notes


def _no_looser(rule, fields):
    """`fields`, except where the live `rule` is stricter."""
    kept = dict(fields)
    for key, wanted in fields.items():
        live = rule.get(key)
        if key in STRICTER_WHEN_ON:
            kept[key] = wanted or bool(live)
        elif key in ("enable_push", "enable_bypass_allowlist") and live is False:
            kept[key] = False
        elif key == "required_approvals":
            kept[key] = max(wanted, live or 0)
        elif key == "status_check_contexts" and live:
            kept[key] = live + [context for context in wanted if context not in live]
    return kept


def _same(live, wanted):
    """Gitea lists names in its own order, and an older one does not know every field: there it is off."""
    return (
        set(live or []) == set(wanted) if type(wanted) is list else (live or type(wanted)()) == wanted
    )


def plan(doc, get=api):
    """[(method, path, body)] that make Gitea match `doc`, plus notes on what only Gitea has."""
    calls, notes = [], []
    for repo, branches in sorted(doc.items()):
        try:
            existing = {
                rule["rule_name"]: rule for rule in get("GET", f"/repos/{repo}/branch_protections")
            }
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise ValueError(f"{repo}: repository not found; create it first") from None
            raise
        for branch, fields in sorted(branches.items()):
            rule = existing.get(branch)
            if rule is None:
                calls.append(
                    ("POST", f"/repos/{repo}/branch_protections", {"rule_name": branch, **fields})
                )
                continue
            kept = _no_looser(rule, fields)
            notes += [
                f"{repo} {branch}: {key} is stricter in Gitea than in branches.yml (kept)"
                for key, value in sorted(fields.items())
                if (set(kept[key]) != set(value) if type(value) is list else kept[key] != value)
            ]
            changed = {k: v for k, v in sorted(kept.items()) if not _same(rule.get(k), v)}
            if changed:
                calls.append(("PATCH", f"/repos/{repo}/branch_protections/{branch}", changed))
        notes += [
            f"{repo}: rule {name} is not in branches.yml (left as is)"
            for name in sorted(existing.keys() - branches.keys())
        ]
    return calls, notes


def teams(get=api):
    """The calls that make the missing TEAMS."""
    there = {team["name"].lower() for team in get("GET", "/orgs/network/teams?limit=50")}
    return [
        ("POST", "/orgs/network/teams", {"name": name, **team})
        for name, team in TEAMS.items()
        if name not in there
    ]


def carry_out(method, path, body, send=api):
    """One planned call. Gitea takes the repositories of a new team one by one."""
    names = body.get("repositories", [])
    made = send(method, path, {key: value for key, value in body.items() if key != "repositories"})
    try:
        for name in names:
            send("PUT", f"/teams/{made['id']}/repos/network/{name}")
    except OSError:
        # A team that is there is never changed, so this one would never get the rest.
        send("DELETE", f"/teams/{made['id']}")
        raise


def digest(calls):
    target = os.environ["NETOPS_GITEA"].rstrip("/")
    return sha256(json.dumps([target, calls], sort_keys=True).encode()).hexdigest()


def main(argv):
    if argv != ["plan"] and not (len(argv) == 2 and argv[0] == "apply"):
        raise SystemExit("usage: python -m tools.gitea plan | apply SHA256")
    doc = load()
    reviewed = REVIEWED
    if _found(api, f"/repos/{FLOWS}") is None:
        doc.pop(FLOWS, None)
        reviewed = [repo for repo in REVIEWED if repo != FLOWS]
    notes = [  # an installation may have its own file (docs/settings.md)
        f"{repo} main: your branches.yml does not say merge_whitelist_usernames: [bootstrap], so whoever may write there can "
        "merge past the platform's look at the approval"
        for repo in reviewed
        if "merge_whitelist_usernames" not in doc.get(repo, {}).get("main", {})
    ]
    notes += approvers(doc, access.load()["people"], api)
    calls, more = plan(doc, api)
    calls += teams(api)
    notes += more
    for method, path, body in calls:
        print(f"{method} {path} {json.dumps(body, sort_keys=True)}")
    for note in notes:
        print("note:", note)
    if not calls:
        print("Gitea matches gitops/gitea/branches.yml and has the teams.")
        return 0
    if argv[0] == "plan":
        print(f"Plan sha256: {digest(calls)}")
        return 0
    if argv[1] != digest(calls):
        raise SystemExit("Plan changed since review; plan again.")
    for call in calls:
        carry_out(*call)
    print(f"Applied {len(calls)} change(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
