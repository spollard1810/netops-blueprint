"""Node-RED: `sh setup.sh flows` (docs/flows.md). Adds what is missing and starts it; safe to run again.

Its accounts, each for one thing: Gitea `netops-flows` writes only the repository network/flows; NetBox `netops-flows` only
reads; Semaphore `flows` starts only the port actions.
"""

import base64

import yaml

from .install import _gitea_token, _gitea_user, _netbox_token, _start, inventory
from .services import (
    ROOT,
    Http,
    Stopped,
    ask_proposer,
    gitea,
    netbox,
    password,
    publish,
    reviewed,
    run,
    settings,
    stored,
    web,
)

REPOSITORY = "network/flows"
ACCOUNT = "netops-flows"  # in Gitea and in NetBox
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
    _gitea_user(ACCOUNT, "--random-password")
    api.call("PUT", f"/repos/{REPOSITORY}/collaborators/{ACCOUNT}", {"permission": "write"})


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
    ask_proposer()
    publish(files, "Flows may start port actions", say)


def _tokens():
    """The logins of Node-RED in compose.env, each written down the moment it exists."""
    # Gitea shows its tokens only to a name with a password. It takes a token for that, too.
    login = base64.b64encode(f"bootstrap:{stored('gitea-token-admin')}".encode()).decode()
    git = Http("http://127.0.0.1:3000/api/v1", "Basic " + login, "Gitea")
    path = f"/users/{ACCOUNT}/tokens"
    rows = git.call("GET", path + "?limit=50")
    _only(
        "FLOWS_GIT_TOKEN",
        git,
        [(row["token_last_eight"], f"{path}/{row['id']}") for row in rows],
        lambda token: token[-8:],
        lambda: _gitea_token(ACCOUNT, "write:repository").strip(),
    )
    api = netbox()
    rows = api.call("GET", f"users/tokens/?user={ACCOUNT}&limit=1000")["results"]
    _only(
        "FLOWS_NETBOX_TOKEN",
        api,
        [(row["key"], f"users/tokens/{row['id']}/") for row in rows],
        lambda token: token.removeprefix("nbt_").partition(".")[0],
        lambda: _netbox_token(ACCOUNT, password(ACCOUNT), write=False),
    )
    if not stored("semaphore-token-flows"):
        run("python3", "tools/push_setup.py", "flows")  # revokes older ones by itself
    settings.set(FLOWS_SEMAPHORE_TOKEN=stored("semaphore-token-flows"))


def _only(key, api, there, name, new):
    """The token in compose.env is the only one the account has. `there`: [(name of a token, its address)].

    Any other is from a run that stopped before it was written down, or from before a rotation: nobody has it, and it would
    work for ever."""
    if name(settings.get(key)) not in dict(there):
        settings.set(**{key: new()})
    for other, address in there:
        if other != name(settings.get(key)):
            api.call("DELETE", address)


def on():
    def say(text):
        print("   ", text, flush=True)

    print("[1/4] Rights", flush=True)
    _allowed(say)  # waits for somebody's approval; until then nothing gets a login
    print("[2/4] Repository for the flows", flush=True)
    _repository()
    reviewed("gitea-objects.sh")  # what is in it runs within a minute, so its main is protected first
    print("[3/4] Accounts", flush=True)
    inventory()
    _tokens()
    reviewed("semaphore-objects.sh")
    print("[4/4] Starting (the first time takes some minutes)", flush=True)
    profiles = settings.get("COMPOSE_PROFILES").split(",")
    settings.set(
        FLOWS_URL="http://node-red:1880/hook/endpoint",
        COMPOSE_PROFILES=",".join(dict.fromkeys([*profiles, "flows"])),
    )
    _start("up")
    print(
        f"\nNode-RED: {web('flows')}  (user admin, or your name and password in Gitea; docs/flows.md)"
    )
