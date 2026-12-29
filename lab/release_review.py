"""Lab only: a second, synthetic person for a disposable guest, and the check that it is one.

The installation wants somebody other than the author twice: an approval in Gitea (gitops/gitea/branches.yml), and the merge of
a branch in NetBox (netops_inventory.approval). A disposable lab guest has nobody else:
  * `propose`, with `reviewing` and `approve`: the Gitea user `lab-reviewer` (no administrator, write on the repository it
    reviews) approves exactly the head commit a test names. It never merges.
  * `sign_in` and `merge`: NetBox as one of two people who are in automation/access.yml (lab/live_setup.py puts them there).
    One prepares a branch, the other one merges it.
Both refuse anywhere but in a lab/vm.sh guest. `lab` is what every script that touches lab switches asks first; for a shell
script: `python -m lab.release_review`.
"""

import base64
import os
import pwd
import secrets
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import cache
from ipaddress import ip_network
from pathlib import Path
from urllib.parse import quote

import requests
import yaml

from netops_inventory import onboard
from tools.setup.services import (
    ROOT,
    Http,
    Stopped,
    gitea,
    inside,
    netbox,
    publish,
    set_proposer,
    settings,
    stored,
)
from tools.setup.yours import MAIN, fetch, git, home, listed

REVIEWER = "lab-reviewer"
OPERATOR = "lab-operator"  # whoever runs setup.sh in the guest
ACCESS = "automation/access.yml"
PEOPLE = {name: {"operator": name, "privileged": name + "-adm"} for name in ("lab-alice", "lab-bob")}
NETWORK = ip_network("172.31.0.0/24")  # netops-mgmt, where the lab switches are
SWITCHES = {
    row["name"]: row["address"]
    for row in yaml.safe_load((ROOT / "lab/devices/inventory.yml").read_text("utf-8"))
}
ADDED = {"lab-sw3": "172.31.0.15"}  # lab/onboard_live.sh starts it
REPOSITORIES = ("network/blueprint", "network/settings")
INSTANCE = Path("/var/lib/cloud/data/instance-id")
INHERITED = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "COMPOSE_FILE",
    "COMPOSE_PROJECT_NAME",
    "DATABASE_URL",
    "PGHOST",
)


def require(condition, failure):
    if not condition:
        raise SystemExit(f"lab review refused: {failure}")


def guard():
    """Only the installation of a disposable lab/vm.sh guest, from its own checkout."""
    require(
        INSTANCE.is_file()
        and INSTANCE.read_text().strip() in ("netops-24.04", "netops-26.04")
        and subprocess.check_output(["systemd-detect-virt"], text=True).strip() == "kvm",
        "not a disposable lab/vm.sh guest",
    )
    require(pwd.getpwuid(os.getuid()).pw_name == "netadmin", "run as the lab account netadmin")
    require(ROOT == Path("/home/netadmin/netops"), "not the lab guest's checkout")
    require(
        not any(os.environ.get(name) for name in INHERITED),
        "inherited Docker or database endpoints are refused",
    )
    require(settings.path.is_file() and stored("gitea-token-admin"), "nothing is installed")


def strangers(networks, devices):
    """What jobs may contact here besides the lab's own switches: `management_networks`, and rows of the device list."""
    ours = SWITCHES | ADDED
    return [
        *(str(net) for net in networks if net.version != NETWORK.version or not net.subnet_of(NETWORK)),
        *(
            f"{row['name']} {row['address']}"
            for row in devices
            if ours.get(row["name"]) != row["address"]
        ),
    ]


@cache
def lab():
    """Before a script reads a login or touches anything: a disposable guest whose jobs know nothing but lab switches."""
    guard()
    scope = ROOT / "inventory/onboarding.yml"
    require(scope.is_file(), "no lab is set up here (docs/lab.md)")
    listed = yaml.safe_load(inside("worker", "cat", "/srv/inventory/devices.yml", check=False)) or []
    others = strangers(onboard.networks(scope), listed)
    require(
        not others, f"this installation may contact more than the lab switches: {', '.join(others[:5])}"
    )


def account(name, *repositories):
    """Gitea as the guest-local user `name` (no administrator) with write on `repositories`; made when missing."""
    guard()
    listed = inside("gitea", "gitea", "admin", "user", "list", user="git").splitlines()[1:]
    if not any(row.split()[1] == name for row in listed):
        inside(
            *("gitea", "gitea", "admin", "user", "create", "--username", name),
            *(
                "--email",
                f"{name}@netops.internal",
                "--random-password",
                "--must-change-password=false",
            ),
            user="git",
        )
    admin = gitea()
    require(not admin.call("GET", f"/users/{name}")["is_admin"], f"{name} is an administrator")
    for repository in repositories:
        admin.call("PUT", f"/repos/{repository}/collaborators/{name}", {"permission": "write"})
    # A new token each time: a rollback may have taken the user and every earlier token away.
    token = inside(
        *("gitea", "gitea", "admin", "user", "generate-access-token", "--username", name),
        *("--token-name", "lab-" + secrets.token_hex(4), "--scopes", "write:repository", "--raw"),
        user="git",
    ).strip()
    return Http("http://127.0.0.1:3000/api/v1", "token " + token, f"Gitea as {name}")


def operator():
    """What the person at the terminal of the guest answers when setup.sh asks for an account in Gitea."""
    account(OPERATOR)
    return set_proposer(OPERATOR)


def _content(api, repository, path, commit):
    found = api.call("GET", f"/repos/{repository}/contents/{quote(path)}?ref={commit}", missing=True)
    return None if found is None else base64.b64decode(found["content"])


def changes(api, repository, number, commit):
    """{path: its bytes at `commit`, None when removed} of what pull request `number` changes."""
    rows = api.call("GET", f"/repos/{repository}/pulls/{number}/files?limit=50")
    return {
        row["filename"]: None
        if row["status"] == "deleted"
        else _content(api, repository, row["filename"], commit)
        for row in rows
    }


def approve(repository, number, commit, files=None):
    """The reviewer's APPROVED on exactly `commit` of open pull request `number`; returns the reviewer's login.

    `files`: {path: bytes}: the pull request must change exactly these, to exactly this content.
    """
    require(repository in REPOSITORIES, "not a repository of this platform")
    reviewer = account(REVIEWER, repository)
    path = f"/repos/{repository}/pulls/{number}"
    pull = reviewer.call("GET", path)
    require(
        pull["state"] == "open" and pull["head"]["sha"] == commit,
        "the pull request is not at the commit to review",
    )
    require(pull["user"]["login"] != REVIEWER, "nobody approves their own pull request")
    require(
        files is None or changes(reviewer, repository, number, commit) == files,
        "the pull request does not hold exactly the content to review",
    )
    body = {"event": "APPROVED", "commit_id": commit, "body": "Lab review of this commit"}
    review = reviewer.call("POST", f"{path}/reviews", body)
    require(
        review["state"] == "APPROVED"
        and review["official"]
        and not review["stale"]
        and review["commit_id"] == commit,
        "Gitea did not count the approval",
    )
    return REVIEWER


@contextmanager
def reviewing(*contents):
    """While the block runs, approve every open pull request that changes exactly one of `contents` ({path: bytes})."""
    guard()
    done = threading.Event()

    def watch():
        api, approved = gitea(), set()
        while not done.wait(5):
            for repository in REPOSITORIES:
                try:
                    for pull in api.call("GET", f"/repos/{repository}/pulls?state=open&limit=50") or []:
                        key = (repository, pull["number"], pull["head"]["sha"])
                        if key in approved:
                            continue
                        found = changes(api, *key)
                        if found in contents:
                            approve(*key, files=found)
                            approved.add(key)
                            print(f"ok   the lab reviewer approved {repository} #{key[1]}", flush=True)
                # A head that moved, or Gitea restarting: the next round looks again.
                except SystemExit as refused:
                    print(refused, flush=True)
                except (Stopped, requests.RequestException) as problem:
                    print(f"lab review will look again: {type(problem).__name__}", flush=True)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def merged(path):
    """A settings file as it is merged now; "" when there is none."""
    fetch(home())
    return git("show", f"{MAIN}:{path}") if path in listed(MAIN) else ""


def propose(files, title):
    """Settings ({path: text}) go the way they always go: proposal, checks, somebody else's approval, merge, the platform."""
    operator()
    new = {path: text.encode() for path, text in files.items() if text != merged(path)}
    with reviewing(new):  # what is merged with the same text already is in no pull request
        publish(files, title, print)


def with_people(access):
    """The text of automation/access.yml, which names nobody after an installation, with the lab's two people."""
    rows = [
        f"  {name}: {{operator: {roles['operator']}, privileged: {roles['privileged']}}}"
        for name, roles in PEOPLE.items()
    ]
    return access.replace("people: {}", "people:" + "\n".join(["", *rows]))


def new_password():
    return "Lab-1" + secrets.token_urlsafe(24)  # NetBox wants a digit and both kinds of letters


def sign_in(account):
    """NetBox as one of the lab's people, with the rights everybody in that group has. The token ends by itself."""
    lab()
    admin, word = netbox(), new_password()
    found = admin.call("GET", f"users/users/?username={account}")["results"]
    require(found, f"{account} has no account in NetBox: lab/live_setup.py makes it")
    admin.call("PATCH", f"users/users/{found[0]['id']}/", {"password": word})
    login = {"username": account, "password": word, "write_enabled": True, "version": 2}
    login["expires"] = (datetime.now(UTC) + timedelta(hours=8)).isoformat()
    made = Http(admin.base, name="NetBox").call("POST", "users/tokens/provision/", login)
    return Http(admin.base, f"Bearer nbt_{made['key']}.{made['token']}", f"NetBox as {account}")


def merge(person, branch, minutes=5):
    """`person` merges the branch. What NetBox says against it, for example that they prepared it themselves, is Stopped."""
    path = f"plugins/branching/branches/{branch['id']}/"
    job = person.call("POST", path + "merge/", {"commit": True})
    end = time.monotonic() + minutes * 60
    while job["status"]["value"] not in ("completed", "errored", "failed"):
        if time.monotonic() > end:
            raise Stopped(f"the merge of {branch['name']} is still running after {minutes} minutes")
        time.sleep(2)
        job = person.call("GET", f"core/jobs/{job['id']}/")
    state = person.call("GET", path)["status"]["value"]
    if job["status"]["value"] != "completed" or state != "merged":
        raise Stopped(f"branch {branch['name']} is {state}: {job['error'] or job['status']['value']}")


if __name__ == "__main__":
    lab()
