"""Read what is on an unmerged Git branch, and propose a change as a pull request. Nothing here can merge."""

import base64
import io
import os
import re
import subprocess
import tarfile

from netops_inventory.source import Refusal, endpoint, request

from . import Refused

REPOSITORY = "/api/v1/repos/network/blueprint"


def git(*command):
    done = subprocess.run(["git", *command], capture_output=True, timeout=60)
    return done.stdout if done.returncode == 0 else None


def fetch(branch):
    """Make FETCH_HEAD this branch of the repository the job was cloned from."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", branch) or ".." in branch:
        raise Refused("invalid branch name")
    if git("fetch", "-q", "--depth=1", "origin", f"refs/heads/{branch}") is None:
        raise Refused(f"there is no branch {branch} in Gitea")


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
    """The web address of a new pull request with these {path: text}."""
    base = endpoint("GITEA_URL") + REPOSITORY
    headers = {"Authorization": "token " + os.environ["GITEA_TOKEN"]}

    def call(method, path, **kwargs):
        try:
            return request(method, base + path, headers=headers, **kwargs).json()
        except Refusal as answer:
            if method == "GET" and answer.status == 404:
                return None
            if answer.status in (409, 422):
                raise Refused(
                    f"Gitea already has a proposal with this name (branch {branch}): merge or delete it first"
                ) from None
            raise

    changes = []
    for path, content in files.items():
        now = call("GET", f"/contents/{path}", params={"ref": "main"})
        change = {"path": path, "content": base64.b64encode(content.encode()).decode()}
        changes.append(
            change | ({"operation": "update", "sha": now["sha"]} if now else {"operation": "create"})
        )
    call(
        "POST",
        "/contents",
        json={"branch": "main", "new_branch": branch, "message": title, "files": changes},
    )
    made = call("POST", "/pulls", json={"base": "main", "head": branch, "title": title, "body": body})
    return made["html_url"]
