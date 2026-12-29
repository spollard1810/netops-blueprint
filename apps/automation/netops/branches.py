"""Read what is on an unmerged Git branch, and propose a change as a pull request. Nothing here can merge."""

import base64
import io
import os
import re
import subprocess
import tarfile
from urllib.parse import urlsplit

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


def work_host(url):
    """Reject public GitHub and ambiguous host names. Workplace approval is still required."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        port = parts.port
    except ValueError:
        return False
    return (
        bool(re.fullmatch(r"[a-z0-9.-]+", host))
        and port != 0
        and not any(char.isspace() for char in url)
        and not ("." + host).endswith((".github.com", ".githubusercontent.com", ".github.io"))
    )


def propose(files, branch, title, body, made_from=None, started_by=""):
    """(number, web address) of a new pull request with these {path: text}, where the settings live (automation/secrets.yml
    `settings/propose`): network/settings in Gitea, or a private GitHub Enterprise server.

    `made_from`: {path: text} the change was made from. When main says something else by now, the proposal would take that
    back, so there is none. `started_by`: who asked for it, and so is not the one to approve it. The pull request comes from an
    account of the platform; the name is the last line of its text and, where nobody can edit it, of its commits."""
    api = endpoint("SETTINGS_API")
    if not work_host(api):
        raise Refused("Settings proposals require a work Git server, not public GitHub")
    base = api + f"/repos/{os.environ['SETTINGS_REPOSITORY']}"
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

    by = f"\n\nStarted by: {started_by}" if started_by else ""
    changes = []
    for path, content in files.items():
        now = call("GET", f"/contents/{path}", params={"ref": "main"})
        if now and made_from is not None:
            if base64.b64decode(now["content"]).decode() != made_from.get(path):
                raise Refused(
                    f"{path} was changed in {os.environ['SETTINGS_REPOSITORY']}, and that is not in force yet: the pull request "
                    "settings/main in network/blueprint waits for an approval. Try again once it is merged"
                )
        change = {"path": path, "content": base64.b64encode(content.encode()).decode()}
        changes.append(change | ({"sha": now["sha"]} if now else {}))
    if github:  # one commit per file is all its API does without more ado
        head = call("GET", "/git/ref/heads/main")["object"]["sha"]
        call("POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": head})
        for change in changes:
            path = change.pop("path")
            last = call(
                "PUT", f"/contents/{path}", json=change | {"message": title + by, "branch": branch}
            )
    else:
        for change in changes:
            change["operation"] = "update" if "sha" in change else "create"
        last = call(
            "POST",
            "/contents",
            json={"branch": "main", "new_branch": branch, "message": title + by, "files": changes},
        )
    made = call(
        "POST", "/pulls", json={"base": "main", "head": branch, "title": title, "body": body + by}
    )
    # The same rule as tools/setup/services.py, new_pull: nobody would know who pushed to it before it was open.
    if made["head"]["sha"] != last["commit"]["sha"]:
        call("PATCH", f"/pulls/{made['number']}", json={"state": "closed"})
        raise Refused(
            f"somebody changed the branch {branch} at that moment, so its proposal was closed again"
        )
    return made["number"], made["html_url"] if github else ""
