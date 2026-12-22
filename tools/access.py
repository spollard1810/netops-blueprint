"""Semaphore access as code: automation/access.yml (who is a member of which project, with which role).

`python -m tools.access check | members`
  check     validate the file (automation/validate.sh, automation/semaphore-objects.sh)
  members   expected members per Semaphore project as JSON (drift report in automation/semaphore-objects.sh)
"""

import json
import re
import sys
from pathlib import Path

import yaml

FILE = Path(__file__).resolve().parents[1] / "automation" / "access.yml"
ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}")
READ, WRITE = "NetOps", "NetOps write"


def load(path=FILE):
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.keys() != {"people", "viewers"}:
        raise ValueError("access.yml needs exactly people and viewers")
    people, viewers = doc["people"], doc["viewers"]
    if not isinstance(people, dict) or not isinstance(viewers, list):
        raise ValueError("people is a mapping ({} when empty), viewers a list ([] when empty)")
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
    return doc


def members(doc):
    """{project name: {account: role}} that gitops/semaphore/access.tf assigns."""
    read = {roles["operator"]: "task_runner" for roles in doc["people"].values()}
    read.update({account: "guest" for account in doc["viewers"]})
    write = {
        roles["privileged"]: "task_runner" for roles in doc["people"].values() if "privileged" in roles
    }
    return {READ: read, WRITE: write}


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
