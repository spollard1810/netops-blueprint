"""Gitea branch protection as code: gitops/gitea/branches.yml.

`python -m tools.gitea plan | apply SHA256`, run by automation/gitea-objects.sh. Environment: NETOPS_GITEA (base
URL) and GITEA_TOKEN (a site administrator's token). `plan` prints every API call needed to make Gitea match the
file and `Plan sha256: <digest>`; `apply` plans again and refuses unless the digest is the reviewed one. A field
the file does not list is left as Gitea has it; a rule Gitea has and the file does not list is reported, never
deleted.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from hashlib import sha256
from pathlib import Path

import yaml

FILE = Path(__file__).resolve().parents[1] / "gitops" / "gitea" / "branches.yml"
FIELDS = {
    "enable_push": bool,
    "enable_push_whitelist": bool,
    "push_whitelist_usernames": list,
    "push_whitelist_deploy_keys": bool,
    "enable_status_check": bool,
    "status_check_contexts": list,
    "required_approvals": int,
    "dismiss_stale_approvals": bool,
    "block_on_rejected_reviews": bool,
    "block_on_outdated_branch": bool,
    "require_signed_commits": bool,
}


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


def plan(doc, get=api):
    """[(method, path, body)] that make Gitea match `doc`, plus notes on rules only Gitea has."""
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
            changed = {k: v for k, v in sorted(fields.items()) if rule.get(k) != v}
            if changed:
                calls.append(("PATCH", f"/repos/{repo}/branch_protections/{branch}", changed))
        notes += [
            f"{repo}: rule {name} is not in branches.yml (left as is)"
            for name in sorted(existing.keys() - branches.keys())
        ]
    return calls, notes


def digest(calls):
    target = os.environ["NETOPS_GITEA"].rstrip("/")
    return sha256(json.dumps([target, calls], sort_keys=True).encode()).hexdigest()


def main(argv):
    if argv != ["plan"] and not (len(argv) == 2 and argv[0] == "apply"):
        raise SystemExit("usage: python -m tools.gitea plan | apply SHA256")
    calls, notes = plan(load())
    for method, path, body in calls:
        print(f"{method} {path} {json.dumps(body, sort_keys=True)}")
    for note in notes:
        print("note:", note)
    if not calls:
        print("Gitea matches gitops/gitea/branches.yml.")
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
