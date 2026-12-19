"""Semaphore access as code: automation/access.yml (project roles, and who may approve whose plan).

`python -m tools.access check | members | approve ACCOUNT`
  check     validate the file (automation/validate.sh, automation/semaphore-objects.sh)
  members   expected members per Semaphore project as JSON (drift report in automation/semaphore-objects.sh)
  approve   planner accounts of one digest as a JSON list on stdin; exit 0 only if ACCOUNT may apply it
            (automation/_approval.yml)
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
            or not roles.keys() <= {"operator", "approver"}
        ):
            raise ValueError(f"{person}: needs operator and, for approvers, approver")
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
        roles["approver"]: "task_runner" for roles in doc["people"].values() if "approver" in roles
    }
    return {READ: read, WRITE: write}


def person_of(doc, account):
    for person, roles in doc["people"].items():
        if account.lower() in (a.lower() for a in roles.values()):
            return person
    return None


def approve(doc, applier, planners):
    """The approving person, or ValueError: the applier must be an approver account of someone who did not plan."""
    person = person_of(doc, applier)
    if person is None or doc["people"][person].get("approver", "").lower() != applier.lower():
        raise ValueError(f"{applier} is not an approver account in automation/access.yml")
    if not planners:
        raise ValueError(
            "no recorded plan for this digest; run the `<job> plan` template in NetOps first"
        )
    if any(person_of(doc, planner) == person for planner in planners):
        raise ValueError(f"{person} planned this change; another person must approve it")
    return person


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        access = load()
        if args == ["check"]:
            print(f"Valid access: {len(access['people'])} people, {len(access['viewers'])} viewers")
        elif args == ["members"]:
            print(json.dumps(members(access), sort_keys=True))
        elif len(args) == 2 and args[0] == "approve":
            planned = json.load(sys.stdin)
            if not isinstance(planned, list) or not all(isinstance(p, str) for p in planned):
                raise ValueError("expected a JSON list of planner accounts on stdin")
            print(json.dumps({"approver": approve(access, args[1], planned), "planners": planned}))
        else:
            raise SystemExit("usage: python -m tools.access check | members | approve ACCOUNT")
    except ValueError as error:
        raise SystemExit(f"refused: {error}") from None
