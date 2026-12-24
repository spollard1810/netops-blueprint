"""Node-RED: `sh setup.sh flows` (docs/flows.md). Adds what is missing and starts it; safe to run again.

Its accounts, each for one thing: Gitea `netops-flows` writes only the repository network/flows; NetBox `netops-flows` only
reads; Semaphore `flows` starts only the port actions.
"""

import base64

import yaml

from .install import _gitea_token, _gitea_user, _netbox_token, _start, inventory
from .services import (
    ROOT,
    Stopped,
    gitea,
    password,
    publish,
    reviewed,
    run,
    settings,
    stored,
    web,
)

REPOSITORY = "network/flows"
ACCESS = "automation/access.yml"
README = """# Flows

What runs in Node-RED. Every Deploy there is a commit here, and a merge here goes live within a minute. Nothing in these files
is secret: logins typed into nodes stay on the server.
"""


def _repository():
    """The repository, with the first flows in it."""
    api = gitea()
    if api.call("GET", f"/repos/{REPOSITORY}", missing=True) is None:
        body = {"name": "flows", "private": True, "auto_init": False, "default_branch": "main"}
        api.call("POST", "/orgs/network/repos", body)
    if api.call("GET", f"/repos/{REPOSITORY}/branches/main", missing=True) is None:
        first = {
            "flows.json": (ROOT / "examples" / "flows.json").read_text(encoding="utf-8"),
            "README.md": README,
        }
        files = [
            {"operation": "create", "path": path, "content": base64.b64encode(text.encode()).decode()}
            for path, text in first.items()
        ]
        api.call(
            "POST",
            f"/repos/{REPOSITORY}/contents",
            {"branch": "main", "message": "First flows", "files": files},
        )
    _gitea_user("netops-flows", "--random-password")
    api.call("PUT", f"/repos/{REPOSITORY}/collaborators/netops-flows", {"permission": "write"})


def _allowed(say):
    """Semaphore's account `flows` may start port actions: a line in access.yml, by pull request like every right."""
    path = ROOT / ACCESS
    text = path.read_text(encoding="utf-8")
    if "flows" in yaml.safe_load(text)["services"]:
        return
    files = {ACCESS: text.replace("\nservices:\n", "\nservices:\n  flows: [act]\n", 1)}
    if "flows" not in yaml.safe_load(files[ACCESS])["services"]:
        raise Stopped(
            f"{ACCESS} has no plain `services:` line. Add `flows: [act]` under it by pull request, then again"
        )
    publish(files, "Flows may start port actions", say)


def on():
    def say(text):
        print("   ", text, flush=True)

    print("[1/4] Repository for the flows", flush=True)
    _repository()
    print("[2/4] Accounts", flush=True)
    inventory()
    known = settings.get
    values = {
        "FLOWS_GIT_TOKEN": known("FLOWS_GIT_TOKEN")
        or _gitea_token("netops-flows", "write:repository").strip(),
        "FLOWS_NETBOX_TOKEN": known("FLOWS_NETBOX_TOKEN")
        or _netbox_token("netops-flows", password("netops-flows")),
    }
    if not stored("semaphore-token-flows"):
        run("python3", "tools/push_setup.py", "flows")
    values["FLOWS_SEMAPHORE_TOKEN"] = stored("semaphore-token-flows")
    print("[3/4] Rights", flush=True)
    _allowed(say)
    reviewed("semaphore-objects.sh")
    print("[4/4] Starting (the first time takes some minutes)", flush=True)
    profiles = known("COMPOSE_PROFILES").split(",")
    settings.set(
        **values,
        FLOWS_URL="http://node-red:1880/hook/endpoint",
        COMPOSE_PROFILES=",".join(dict.fromkeys([*profiles, "flows"])),
    )
    _start("up")
    print(
        f"\nNode-RED: {web('flows')}  (user admin, or your name and password in Gitea; docs/flows.md)"
    )
