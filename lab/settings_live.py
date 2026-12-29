"""Lab only, on the platform host: python -m lab.settings_live

A change to a setting goes the way a colleague's goes: a pull request in network/settings in Gitea. It gets the platform's check, is
approved by somebody else (here the synthetic reviewer of lab.release_review, who also approves the same content on
network/blueprint), is merged, and is live without anybody doing more: in network/blueprint, in this folder and in NetBox.
A file that is no setting is refused, and cannot be merged. At the end everything is as before. About fifteen minutes.
"""

import base64
import secrets
import time

from lab import release_review
from tools.setup.services import ROOT, Stopped, gitea, netbox
from tools.setup.yours import REPOSITORY, STATUS

release_review.guard()

FILE = "standards/contexts/global.yml"
api, repo = gitea(), f"/repos/{REPOSITORY}"


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def wait(label, test, limit=900):
    start = time.monotonic()
    while not test():
        if time.monotonic() - start > limit:
            raise SystemExit(f"FAIL {label}: not after {limit // 60} minutes")
        time.sleep(5)
    print(f"ok   {label} ({(time.monotonic() - start) / 60:.0f} min)", flush=True)


def propose(path, text):
    """(number, commit) of a pull request made in the browser."""
    branch = "lab-" + secrets.token_hex(3)
    now = api.call("GET", f"{repo}/contents/{path}?ref=main", missing=True)
    change = {"path": path, "content": base64.b64encode(text.encode()).decode()}
    change |= {"operation": "update", "sha": now["sha"]} if now else {"operation": "create"}
    body = {"branch": "main", "new_branch": branch, "message": "Lab", "files": [change]}
    api.call("POST", f"{repo}/contents", body)
    pull = api.call("POST", f"{repo}/pulls", {"head": branch, "base": "main", "title": f"Lab: {path}"})
    return pull["number"], pull["head"]["sha"]


def told(commit):
    found = api.call("GET", f"{repo}/commits/{commit}/status", missing=True) or {}
    return next((s["status"] for s in found.get("statuses") or [] if s["context"] == STATUS), "")


def merge(number):
    api.call("POST", f"{repo}/pulls/{number}/merge", {"Do": "merge", "delete_branch_after_merge": True})


def live(text):
    """The standard's values in NetBox, which it renders for every switch."""
    found = netbox().call("GET", "extras/config-contexts/?name=Standard%20-%20global")["results"]
    return bool(found) and text in str(found[0]["data"])


def approved_and_merged(number, commit, text, label, test):
    """The reviewer approves exactly this content, on the proposal and on its way into the code; then `test` holds."""
    try:
        merge(number)
    except Stopped as problem:
        expect("its author alone cannot merge it", "approv" in str(problem).lower())
    else:
        raise SystemExit("FAIL merged by its author alone")
    content = {FILE: text.encode()}
    release_review.approve(REPOSITORY, number, commit, content)
    with release_review.reviewing(
        content
    ):  # the platform merges both within a minute after their approval
        wait(label, test)


def main():
    old = base64.b64decode(api.call("GET", f"{repo}/contents/{FILE}?ref=main")["content"]).decode()
    new = old.replace("contact: network-lab", "contact: settings-proof")
    expect("the shipped example is there", new != old)
    number, commit = propose(FILE, new)
    wait("the proposal is being checked", lambda: told(commit) == "pending", 300)
    try:
        merge(number)
    except Stopped:
        print("ok   it cannot be merged before", flush=True)
    else:
        raise SystemExit("FAIL merged without its check")
    wait("the platform accepts it", lambda: told(commit) == "success")
    expect("nothing is live yet", "settings-proof" in (ROOT / FILE).read_text(), False)
    there = lambda: "settings-proof" in (ROOT / FILE).read_text()  # noqa: E731
    approved_and_merged(number, commit, new, "this folder has it", there)
    wait("NetBox has it", lambda: live("settings-proof"), 300)

    number, commit = propose("automation/catalog.yml", "jobs: {}\n")
    wait("code is refused as a setting", lambda: told(commit) == "failure", 300)
    api.call("PATCH", f"{repo}/pulls/{number}", {"state": "closed"})

    number, commit = propose(FILE, old)
    wait("the way back is accepted", lambda: told(commit) == "success")
    as_before = lambda: (ROOT / FILE).read_text() == old  # noqa: E731
    approved_and_merged(number, commit, old, "and everything is as before", as_before)
    print("SETTINGS PASSED")


if __name__ == "__main__":
    main()
