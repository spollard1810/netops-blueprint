"""Semaphore access as code: automation/access.yml (who is a member of which project, with which role).
NetBox group membership from the same file: tools/netbox_access.py.

`python -m tools.access check | members`
  check     validate the file (automation/validate.sh, automation/semaphore-objects.sh)
  members   expected members per Semaphore project as JSON (drift report in automation/semaphore-objects.sh)
"""

import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "automation" / "access.yml"
if not FILE.exists():  # not installed yet: setup.sh starts from this one
    FILE = ROOT / "examples" / "access.yml"
ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}")
READ, AUTO, WRITE, ACT = "NetOps", "NetOps automatic", "NetOps write", "NetOps actions"
PROJECTS = {"read": READ, "auto": AUTO, "write": WRITE, "act": ACT}


def load(path=FILE):
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.keys() != {"people", "viewers", "services"}:
        raise ValueError("access.yml needs exactly people, viewers and services")
    people, viewers, services = doc["people"], doc["viewers"], doc["services"]
    if not isinstance(people, dict) or not isinstance(viewers, list) or not isinstance(services, dict):
        raise ValueError(
            "people and services are mappings ({} when empty), viewers a list ([] when empty)"
        )
    owner = {}

    def claim(account, who):
        if not isinstance(account, str) or not ACCOUNT.fullmatch(account):
            raise ValueError(f"{who}: invalid account {account!r}")
        if account.lower() in owner:
            raise ValueError(f"{account}: listed for {owner[account.lower()]} and {who}")
        owner[account.lower()] = who

    for person, roles in people.items():
        if (
            not isinstance(roles, dict)
            or "operator" not in roles
            or not roles.keys() <= {"operator", "privileged"}
        ):
            raise ValueError(f"{person}: needs operator and, to run applies, privileged")
        for account in roles.values():
            claim(account, person)
    for account in viewers:
        claim(account, "viewers")
    for account, projects in services.items():
        if not isinstance(projects, list) or not projects or set(projects) - {"read", "write", "act"}:
            raise ValueError(
                f"service {account}: projects must be a non-empty list of read, write, act"
            )
        claim(account, "services")
    return doc


def members(doc):
    """{project name: {account: role}} that gitops/semaphore/access.tf assigns."""
    read = {roles["operator"]: "task_runner" for roles in doc["people"].values()}
    read.update({account: "guest" for account in doc["viewers"]})
    write = {
        roles["privileged"]: "task_runner" for roles in doc["people"].values() if "privileged" in roles
    }
    out = {READ: read, AUTO: dict(write), ACT: dict(write), WRITE: write}
    for account, projects in doc["services"].items():
        # Whoever may push may also restart a port.
        for project in {*projects, *(["act"] if "write" in projects else [])}:
            out[PROJECTS[project]][account] = "task_runner"
    return out


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        access = load()
        if args == ["check"]:
            print(f"Valid access: {len(access['people'])} people, {len(access['viewers'])} viewers")
        elif args == ["members"]:
            print(json.dumps(members(access), sort_keys=True))
        else:
            raise SystemExit("usage: python -m tools.access check | members")
    except ValueError as error:
        raise SystemExit(f"refused: {error}") from None
