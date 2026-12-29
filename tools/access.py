"""Semaphore access as code: automation/access.yml (who is a member of which project, with which role).
From the same file: NetBox group membership (tools/netbox_access.py) and who approves in Gitea (tools/gitea.py).

`python -m tools.access check | accounts FOLDER`
  check     validate the file (automation/validate.sh, automation/semaphore-objects.sh)
  accounts  which Semaphore account each listed name is, for OpenTofu (FOLDER/accounts.tfvars.json). Names what a person
            has to settle: listed names without an account (`missing: `, which `sh setup.sh access` ends with as an error),
            and members of a project that neither the file nor OpenTofu put there (`note: `). FOLDER/gone and moved: what
            somebody deleted or renamed in Semaphore, as OpenTofu calls it. Reads
            {"state": `tofu show -json`, "me": token owner, "users": [{id, username}],
            "projects": [{id, name, users, templates, schedules}]} from stdin (automation/semaphore-objects.sh)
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
# OpenTofu's name for what can be made again when somebody deleted it: where Semaphore lists it, and by which id. Keys and
# variable groups are not here, because they hold a login that would be missing afterwards.
LISTS = {
    "semaphoreui_project_user": ("users", "user_id"),
    "semaphoreui_project_template": ("templates", "id"),
    "semaphoreui_project_schedule": ("schedules", "id"),
}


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


def whose(people, login):
    """Whom an account in Git belongs to: names of `people`, or the account itself when nobody is listed with it. Of an Okta
    name Gitea keeps what is before the @, so it can be the account of two people."""
    login = login.lower()
    return {
        person
        for person, roles in people.items()
        if login
        in {name.lower() for account in roles.values() for name in (account, account.split("@")[0])}
    } or {login}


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


def accounts(doc, users):
    """({listed name in lower case: Semaphore's id}, [listed names it has no account for]). Nobody waits for the latter:
    everybody else's access, and above all its removal, goes on."""
    known = {}
    for user in users:
        known.setdefault(user["username"].lower(), []).append(user)
    found, missing = {}, []
    for account in sorted({name for project in members(doc).values() for name in project}):
        same = known.get(account.lower(), [])
        same = [user for user in same if user["username"] == account] or same
        if len(same) == 1:
            found[account.lower()] = same[0]["id"]
        else:
            missing.append(account + (" (several that differ only in capital letters)" if same else ""))
    return found, missing


def renamed(doc, state, found):
    """{listed name: the one its account had when the platform gave it a membership}, where the file still lists that one too. In
    Semaphore every local account may change its own name: with a free one of this file it would get what that person may do."""
    listed = {name.lower() for project in members(doc).values() for name in project}
    before = {}
    for row in made(state, "semaphoreui_project_user"):
        before.setdefault(row["values"]["user_id"], set()).add(row["index"].partition("/")[2])
    return {
        name: sorted(other)[0]
        for name, number in found.items()
        if (other := (before.get(number, set()) & listed) - {name}) and name not in before[number]
    }


def without_account(where, names):
    """The line for listed names `where` has no account for, if there are any."""
    if not names:
        return []
    return [
        f"missing: {where} has no account {', '.join(names)}. One appears at the first Okta sign-in, or the administrator "
        "makes it there"
    ]


def made(state, kind):
    """What OpenTofu made of one kind, as `tofu show -json` writes it."""
    if "format_version" not in state:
        raise ValueError("no OpenTofu state to compare with")
    resources = state.get("values", {}).get("root_module", {}).get("resources", [])
    return [row for row in resources if row["mode"] == "managed" and row["type"] == kind]


def managed(state, kind="semaphoreui_project_user"):
    """{(project id, id): address} of what OpenTofu made of one kind."""
    return {
        (row["values"]["project_id"], row["values"][LISTS[kind][1]]): row["address"]
        for row in made(state, kind)
    }


def gone(current):
    """Addresses of what the platform made and somebody deleted in Semaphore since. The provider fails on each of them, and
    with it every later plan, instead of making it again."""
    found = []
    for kind, (where, _) in LISTS.items():
        have = {(project["id"], row["id"]) for project in current["projects"] for row in project[where]}
        found += [address for at, address in managed(current["state"], kind).items() if at not in have]
    return found


def settled(doc, current, found):
    """What a person did in Semaphore with somebody the file lists, where the provider would only fail:
    moved    {address: new one}. The name is another account than before, because the old one was renamed. A membership
             cannot be handed on, so the old one gets a key in the state that no file lists, and the plan ends it.
    present  {key in access.tf: import ID}. Somebody had added them by hand. Nobody can be added twice, so the plan takes
             this membership over, with the role of the file."""
    projects = {
        row["index"]: row["values"]["id"] for row in made(current["state"], "semaphoreui_project")
    }
    ours = {row["index"]: row for row in made(current["state"], "semaphoreui_project_user")}
    there = {
        (project["id"], user["id"]) for project in current["projects"] for user in project["users"]
    }
    moved, present = {}, {}
    for short, name in PROJECTS.items():
        for account in members(doc)[name]:
            key = f"{short}/{account.lower()}"
            now = projects.get(short), found.get(account.lower())
            row = ours.get(key)
            before = (row["values"]["project_id"], row["values"]["user_id"]) if row else None
            if None in now or before == now:
                continue
            if before in there:
                moved[row["address"]] = row["address"].replace(key, f"{key}#{before[1]}")
            if now in there:
                present[key] = f"project/{now[0]}/user/{now[1]}"
    return moved, present


def unlisted(doc, current):
    """Members somebody added in Semaphore. One in OpenTofu's state is not among them even when the file no longer lists
    it: the state proves the platform added it (by project and user id, never by name), and the plan removes it."""
    ours = managed(current["state"])
    expected = members(doc)
    extra = []
    for project in current["projects"]:
        # The token owner created the projects and stays their owner.
        listed = {account.lower() for account in [current["me"], *expected.get(project["name"], {})]}
        extra += [
            f"{project['name']}: {user['username']} ({user['role']})"
            for user in project["users"]
            if user["username"].lower() not in listed and (project["id"], user["id"]) not in ours
        ]
    return extra


def resolve(doc, current, folder):
    """Writes what OpenTofu needs to `folder`; returns the lines a person should read."""
    if current["me"] not in {user["username"] for user in current["users"]}:
        # Whoever is not in this list loses access: half an answer must never become a plan.
        raise ValueError("Semaphore did not list its accounts")
    found, missing = accounts(doc, current["users"])
    found.pop(
        current["me"].lower(), None
    )  # owns every project, because it made them; a role would only be less
    wrong = renamed(doc, current["state"], found)
    for name in wrong:  # nobody's, until a person has looked
        del found[name]
    moved, present = settled(doc, current, found)
    # Whose account it is beyond doubt, spelled as in the file: a port action takes only these for a person (netops.actions).
    exact = {user["username"]: user["id"] for user in current["users"]}
    names = [roles["privileged"] for roles in doc["people"].values() if "privileged" in roles]
    people = sorted(
        name
        for name in names
        if found.get(name.lower()) is not None and exact.get(name) == found[name.lower()]
    )
    variables = {"accounts": found, "present": present, "people": people}
    (folder / "accounts.tfvars.json").write_text(json.dumps(variables), encoding="utf-8")
    deleted = gone(current)
    (folder / "gone").write_text("".join(f"{at}\n" for at in deleted), encoding="utf-8")
    (folder / "moved").write_text("".join(f"{at} {to}\n" for at, to in moved.items()), encoding="utf-8")
    return [
        *without_account("Semaphore", missing),
        *(
            f"missing: the account {name} in Semaphore was {old} before and has got a new name. It gets no access: give it back its "
            f"old name there, or correct automation/access.yml"
            for name, old in wrong.items()
        ),
        *(f"note: {at} was deleted in Semaphore. What Git still has is made again" for at in deleted),
        *(
            f"note: {who} was added in Semaphore, not by automation/access.yml. It stays: remove it there, or list it"
            for who in unlisted(doc, current)
        ),
    ]


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        access = load()
        if args == ["check"]:
            print(f"Valid access: {len(access['people'])} people, {len(access['viewers'])} viewers")
        elif len(args) == 2 and args[0] == "accounts":
            for line in resolve(access, json.load(sys.stdin), Path(args[1])):
                print(line)
        else:
            raise SystemExit("usage: python -m tools.access check | accounts FOLDER")
    except ValueError as error:
        raise SystemExit(f"refused: {error}") from None
