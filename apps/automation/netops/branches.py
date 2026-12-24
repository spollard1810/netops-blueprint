"""Read what is on an unmerged Git branch, and propose a change as a pull request. Nothing here can merge."""

import base64
import io
import os
import re
import subprocess
import tarfile

from netops_inventory.source import Refusal, endpoint, request

from . import Refused


def git(*command):
    done = subprocess.run(["git", *command], capture_output=True, timeout=60)
    return done.stdout if done.returncode == 0 else None


def fetch(branch):
    """Make FETCH_HEAD this branch of the repository the job was cloned from."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", branch) or ".." in branch:
        raise Refused("invalid branch name")
    # A proposal for the settings is there on top of the code (tools/setup/yours.py), a minute after it was made.
    if all(
        git("fetch", "-q", "--depth=1", "origin", f"refs/heads/{name}") is None
        for name in (f"settings/{branch}", branch)
    ):
        raise Refused(f"there is no branch {branch}, or it was made less than a minute ago")


def text(path):
    """A file of the fetched branch, or None."""
    data = git("show", f"FETCH_HEAD:{path}")
    return None if data is None else data.decode("utf-8")


def unpack(path, folder):
    """A folder of the fetched branch, into `folder`."""
    data = git("archive", "--format=tar", "FETCH_HEAD", path)
    if data is None:
        raise Refused(f"the branch has no {path}/")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(folder, filter="data")


def propose(files, branch, title, body):
    """(number, web address) of a new pull request with these {path: text}, where the settings live (automation/secrets.yml
    `settings/propose`): network/settings in Gitea, or a repository on GitHub."""
    base = endpoint("SETTINGS_API") + f"/repos/{os.environ['SETTINGS_REPOSITORY']}"
    github = os.environ["SETTINGS_KIND"] == "github"
    headers = {"Authorization": ("Bearer " if github else "token ") + os.environ["SETTINGS_TOKEN"]}

    def call(method, path, **kwargs):
        try:
            return request(method, base + path, headers=headers, **kwargs).json()
        except Refusal as answer:
            if method == "GET" and answer.status == 404:
                return None
            if answer.status in (409, 422):
                raise Refused(
                    f"there already is a proposal with this name (branch {branch}): merge or delete it first"
                ) from None
            raise

    changes = []
    for path, content in files.items():
        now = call("GET", f"/contents/{path}", params={"ref": "main"})
        change = {"path": path, "content": base64.b64encode(content.encode()).decode()}
        changes.append(change | ({"sha": now["sha"]} if now else {}))
    if github:  # one commit per file is all its API does without more ado
        head = call("GET", "/git/ref/heads/main")["object"]["sha"]
        call("POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": head})
        for change in changes:
            path = change.pop("path")
            call("PUT", f"/contents/{path}", json=change | {"message": title, "branch": branch})
    else:
        for change in changes:
            change["operation"] = "update" if "sha" in change else "create"
        call(
            "POST",
            "/contents",
            json={"branch": "main", "new_branch": branch, "message": title, "files": changes},
        )
    made = call("POST", "/pulls", json={"base": "main", "head": branch, "title": title, "body": body})
    return made["number"], made["html_url"] if github else ""
