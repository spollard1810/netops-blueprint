"""Everything between "Docker runs" and "an operator can sign in": accounts, repositories, secrets, jobs.

Every stage looks at what is there and adds what is missing, so running it again repairs and never resets. The order
matters: a stage uses what the ones above it made.

A newer version of an existing installation first goes into the platform's Git: proposed, checked and approved. Until then
the installed one goes on. Then comes one backup to go back to, however often the rest has to be repeated, and the stages.
"""

import base64
import json
import os
import re
import secrets as random
import shutil
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from ipaddress import ip_network
from urllib.parse import urlsplit

import pyrage
import yaml

from netops.branches import work_host
from tools.access import PROJECTS

from . import steps, upkeep, yours
from .services import (
    ADMIN,
    BLUEPRINT,
    FOUNDATION,
    GITEA_REPO,
    ROOT,
    STATE,
    Http,
    Jobs,
    Stopped,
    Vault,
    Waiting,
    _overwrites,
    agreed,
    compose,
    follow,
    git,
    gitea,
    in_use,
    inside,
    merge,
    netbox,
    password,
    polling_scope,
    replace,
    reviewed,
    run,
    save,
    script,
    settings,
    sql,
    stored,
    web,
)
from .upkeep import PREVIOUS, TFVARS, UPGRADE, alone, backup, compare_again, renew

OXIDIZED = STATE / "oxidized" / "secrets"
INSTALLED = STATE / "installed"  # _code() of the version whose installation was completed last
# What the two NetBox service logins may touch. Writing never includes deleting, people, tokens, or the templates and
# contexts configurations are rendered from.
WRITES = {"dcim", "ipam", "circuits", "tenancy", "vpn", "wireless", "extras"}
# NetBox's API shows the login of a data source in plain text, to everybody who may see one.
NOT_READ = {"users.token", "core.datasource"}
NOT_WRITTEN = {
    f"extras.{name}"
    for name in (
        "configtemplate",
        "configcontext",
        "configcontextprofile",
        "script",
        "eventrule",
        "webhook",
    )
}


def _proxy():
    """The web proxy setup.sh found in its environment, for what must reach the internet (services/base.yaml).
    Every service is named as direct: a login that goes to one of them must never pass the proxy."""
    ours = {
        name
        for path in (ROOT / "deploy/compose/services").glob("*.yaml")
        for name in yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
    }
    direct = dict.fromkeys(part for part in os.environ.get("NO_PROXY", "").split(",") if part)
    proxy = os.environ.get("HTTPS_PROXY", "")
    return {"NETOPS_PROXY": proxy, "NETOPS_NO_PROXY": ",".join([*direct, *sorted(ours - set(direct))])}


def services():
    """Containers. On a first run also every random password (state/foundation/compose.env)."""
    if not settings.path.exists():
        _start("init", _proxy())
        return
    settings.set(**_proxy())
    address = os.environ.get("EDGE_LAN_ADDRESS")
    if address and not settings.get("EDGE_LAN_ADDRESS"):
        settings.set(EDGE_LAN_ADDRESS=address)
    _start("up")
    _switches()


def _switches():
    """What the services know of the switches' networks, after a newer version started. It can bring Docker networks of its own,
    and Docker chooses their addresses: a switch with an address in one of them could not be reached any more."""
    networks = steps.contacted()
    polling_scope(networks)
    ours = f"label=com.docker.compose.project={settings.get('COMPOSE_PROJECT_NAME')}"
    if clash := steps._docker_networks([ip_network(one) for one in networks], "--filter", ours):
        network, name, used = clash
        raise Stopped(
            f"{network} overlaps {used}, which Docker chose for its network {name}: the server cannot reach your switches "
            "there. docs/server.md (Address conflicts) shows how to move Docker to other addresses. Then run this again."
        )


def _start(verb, env=None):
    try:
        script("foundation.sh", verb, timeout=5400, env=env)
    except Stopped as problem:
        # Compose only says which service is unhealthy; the reason is in that service's log.
        rows = compose(
            "ps", "-a", "--format", "{{.Service}}\t{{.State}}\t{{.Health}}\t{{.ExitCode}}", check=False
        )
        for row in rows.splitlines():
            name, state, health, code = row.split("\t")
            if health == "unhealthy" or state == "restarting" or (state == "exited" and code != "0"):
                last = compose(
                    "logs", "--no-color", "--no-log-prefix", "--tail", "12", name, check=False
                )
                problem = Stopped(f"{problem}\n\nThe service {name} says:\n{last}")
        raise problem from None


def _gitea_user(name, *flags):
    """What Gitea printed when it created the account; "" when it already had it."""
    listed = inside("gitea", "gitea", "admin", "user", "list", user="git").splitlines()[1:]
    if not any(line.split()[1] == name for line in listed):
        return inside(
            *("gitea", "gitea", "admin", "user", "create", "--username", name),
            *("--email", f"{name}@netops.internal", "--must-change-password=false", *flags),
            user="git",
        )
    return ""


def _gitea_token(name, scopes):
    return inside(
        *("gitea", "gitea", "admin", "user", "generate-access-token", "--username", name),
        *("--token-name", "setup-" + random.token_hex(4), "--scopes", scopes, "--raw"),
        user="git",
    )


# A workflow's own token reads and no more, whatever the workflow asks for. By Gitea's default it writes: a job could open
# the pull request for a change, and whoever pushed that change could then approve it. Gitea has a page for this but no
# setting and no API. What an administrator saved on that page stays.
JOB_TOKEN = """
INSERT INTO user_setting (user_id, setting_key, setting_value)
SELECT id, 'actions.config', '{"token_permission_mode": "restricted", "max_token_permissions": {"unit_access_modes":
    {"1": 1, "2": 1, "3": 1, "4": 1, "5": 1, "8": 1, "9": 1, "10": 1}}}'
FROM "user" u WHERE lower_name = 'network' AND NOT EXISTS
    (SELECT 1 FROM user_setting WHERE user_id = u.id AND setting_key = 'actions.config')
"""


def _git_admin():
    """The token everything here uses for Gitea. Emptying its file is how it is replaced."""
    if not stored("gitea-token-admin"):
        save(ADMIN / "gitea-token-admin", _gitea_token("bootstrap", "all"))
        _only_token("bootstrap", stored("gitea-token-admin"))


def git_server():
    """Gitea: administrator, organization, repositories, and this checkout as network/blueprint."""
    if made := _gitea_user("bootstrap", "--admin", "--random-password"):
        save(ADMIN / "gitea-bootstrap", made.split("password is '", 1)[1].split("'", 1)[0] + "\n")
        save(ADMIN / "gitea-token-admin", "")
    _git_admin()
    api = gitea()
    # A first run that was cut off right after it made the account. Later a missing file is somebody's decision.
    if not stored("gitea-bootstrap") and not in_use():
        login = {"source_id": 0, "login_name": "bootstrap", "must_change_password": False}
        api.call("PATCH", "/admin/users/bootstrap", login | {"password": password("gitea-bootstrap")})
    if api.call("GET", "/orgs/network", missing=True) is None:
        api.call("POST", "/orgs", {"username": "network", "visibility": "private"})
    sql("gitea", JOB_TOKEN)
    for name, first in (("blueprint", False), ("settings", False), ("config-archive", True)):
        if api.call("GET", f"/repos/network/{name}", missing=True) is None:
            body = {"name": name, "private": True, "auto_init": first, "default_branch": "main"}
            api.call("POST", "/orgs/network/repos", body)
    # The account the jobs clone with: reads this one repository.
    if _gitea_user("semaphore", "--random-password"):
        save(ADMIN / "gitea-token-read", "")
    if not stored("gitea-token-read"):
        save(ADMIN / "gitea-token-read", _gitea_token("semaphore", "read:repository"))
    api.call("PUT", f"/repos/{BLUEPRINT}/collaborators/semaphore", {"permission": "read"})
    if api.call("GET", f"/repos/{BLUEPRINT}/branches/main", missing=True) is None:
        # New repositories have no Actions (services/gitea.yaml). This one needs them: its checks decide what is merged.
        api.call("PATCH", f"/repos/{BLUEPRINT}", {"has_actions": True})
        if not (ROOT / ".git").exists():
            git("init", "-q", "-b", "main")
        if git("status", "--porcelain"):
            git("add", "-A")
            git("commit", "-q", "-m", "Settings of this installation")
        git("push", "-q", GITEA_REPO, "HEAD:refs/heads/main")
        yours.released("HEAD")
    names = git("ls-files", "-z", "--", *yours.SEED).split("\0")
    yours.start({name: (ROOT / name).read_text(encoding="utf-8") for name in names if name})
    for name in (BLUEPRINT, yours.REPOSITORY):
        _listed(name)


def _listed(repository):
    """Gitea lists the main branch. When its first push was cut off, Git has it and Gitea does not know: it takes the repository
    for empty and refuses every pull request, and the same push again tells it nothing. One of another branch does."""
    api, remote = gitea(), f"http://127.0.0.1:3000/{repository}.git"
    for told in (False, True):
        for _ in range(10):  # it notes a push a moment later
            if api.call("GET", f"/repos/{repository}/branches/main", missing=True) is not None:
                return
            time.sleep(1)
        if not told:
            git("fetch", "-q", remote, "main")
            git("push", "-q", remote, "FETCH_HEAD:refs/heads/setup")
            git("push", "-q", remote, ":refs/heads/setup")
    raise Stopped(
        f"Gitea does not list the branch main of {repository}. What it says: sh automation/foundation.sh logs gitea"
    )


def check_runner():
    """Gitea knows its check runner, and no other of that name: every check gets a new one (services/ci.yaml)."""
    api = gitea()

    def listed():
        return api.call("GET", "/admin/actions/runners?limit=50")["runners"]

    def gone(runner):
        # Stopped before it got a job. Or a lasting one of an older version: every job could read its login.
        ours = runner["name"] == "netops-ci"
        return ours and (runner["status"] == "offline" or not runner["ephemeral"])

    while left := [runner["id"] for runner in listed() if gone(runner)]:
        for number in left:
            api.call("DELETE", f"/admin/actions/runners/{number}", missing=True)
    # The volume that login was in.
    run("docker", "volume", "rm", "--force", f"{settings.get('COMPOSE_PROJECT_NAME')}_ci", check=False)
    for name in sorted({runner["name"] for runner in listed()} - {"netops-ci"}):
        print(
            f"Gitea has another check runner, {name}. Whoever runs it decides what its checks say. If nobody knows it, "
            "delete it: Site administration, Actions, Runners"
        )
    if "ci" in settings.get("COMPOSE_PROFILES").split(","):
        for _ in range(60):  # it registers when its container starts, and again after every check
            if any(runner["name"] == "netops-ci" for runner in listed()):
                return
            time.sleep(1)
        raise Stopped(
            "Gitea does not know the check runner. What it says: sh automation/foundation.sh logs ci"
        )


NETBOX_ADMIN = """
import os
from users.models import User
if not User.objects.filter(username="admin").exists():
    User.objects.create_superuser("admin", "admin@netops.internal", os.environ["PASSWORD"])
"""


# The worker does it (netops_netbox/proposals.py): one at a time, within its memory.
BRANCHES = """
from netops_netbox.proposals import bring_along
for name, state in bring_along():
    print("OPEN", name, "is", state)
"""


def _branches():
    """A new version changes NetBox's tables. What people have in open branches comes along, or is named."""
    said = inside(
        *("netbox", "/opt/netbox/venv/bin/python", "/opt/netbox/netbox/manage.py", "shell", "-c"),
        BRANCHES,
    )
    left = [line.removeprefix("OPEN ") for line in said.splitlines() if line.startswith("OPEN ")]
    if left:
        print(
            "These open branches in NetBox cannot be used yet. Open each and choose Migrate; its job says what is wrong: "
            + "; ".join(left),
            flush=True,
        )


def _only_token(account, token):
    """End the tokens that setup made for this account in Gitea before this one: nobody has them any more."""
    # Gitea shows its tokens only to a name with a password. It takes a token for that, too.
    login = base64.b64encode(f"bootstrap:{stored('gitea-token-admin')}".encode()).decode()
    api = Http("http://127.0.0.1:3000/api/v1", "Basic " + login, "Gitea")
    for row in api.call("GET", f"/users/{account}/tokens?limit=50") or []:
        ours = row["name"].startswith(("setup-", "observed-read-"))
        if ours and row["token_last_eight"] != token.strip()[-8:]:
            api.call("DELETE", f"/users/{account}/tokens/{row['id']}")


def _netbox_token(user, secret, write=True):
    made = Http("http://127.0.0.1:8081/api/", name="NetBox").call(
        "POST",
        "users/tokens/provision/",
        {"username": user, "password": secret, "write_enabled": write, "version": 2},
    )
    return f"nbt_{made['key']}.{made['token']}"


def _netbox_works():
    try:
        netbox().call("GET", "users/users/?limit=1")
        return bool(stored("netbox-token"))
    except Stopped:
        return False


def inventory():
    """NetBox: administrator, and one login each for jobs that read and jobs that write."""
    inside(
        *(
            "netbox",
            "/opt/netbox/venv/bin/python",
            "/opt/netbox/netbox/manage.py",
            "shell",
            "-c",
            NETBOX_ADMIN,
        ),
        env={"PASSWORD": password("netbox-admin")},
    )
    _branches()
    if not _netbox_works():
        save(ADMIN / "netbox-token", _netbox_token("admin", stored("netbox-admin")))
    api = netbox()
    kinds = {
        f"{row['app_label']}.{row['model']}"
        for row in api.call("GET", "core/object-types/?limit=1000")["results"]
        if row.get("public", True)
    }
    writes = {k for k in kinds if k.split(".")[0] in WRITES} - NOT_WRITTEN
    grants = {
        "netops-read": [
            ("NetOps jobs: read", ["view"], kinds - NOT_READ),
            # A push compares the switch with what NetBox renders for it (netops.intent).
            ("NetOps jobs: render", ["render_config"], {"dcim.device"}),
        ],
        # After a push: what the switch has now. Nothing else in NetBox can be changed with it.
        "netops-agreed": [
            ("NetOps push: what a switch has", ["view", "change"], {"netops_netbox.switchports"}),
        ],
        "netops-write": [
            ("NetOps jobs: read", ["view"], kinds - NOT_READ),
            ("NetOps jobs: write", ["add", "change"], writes),
        ],
        # The port actions, which nobody approves: they see ports and note in the journal what they did.
        "netops-journal": [
            ("NetOps actions: see ports", ["view"], {"dcim.device", "dcim.interface"}),
            ("NetOps actions: journal", ["view", "add"], {"extras.journalentry"}),
        ],
        "netops-flows": [("NetOps jobs: read", ["view"], kinds - NOT_READ)],
    }
    ids = {}
    for name in grants:
        found = api.call("GET", f"users/users/?username={name}")["results"]
        if not found:
            body = {"username": name, "password": password(name)}
            found = [api.call("POST", "users/users/", body)]
        ids[name] = found[0]["id"]
    put, changes = [], []
    for title in {title for rows in grants.values() for title, _, _ in rows}:
        users = [ids[n] for n, rows in grants.items() if any(t == title for t, _, _ in rows)]
        actions, types = next((a, k) for rows in grants.values() for t, a, k in rows if t == title)
        body = {"name": title, "users": users, "actions": actions, "object_types": sorted(types)}
        found = api.call("GET", "users/permissions/?name=" + title.replace(" ", "%20"))["results"]
        if not found:
            put.append(("POST", "users/permissions/", body))
            continue
        put.append(("PATCH", f"users/permissions/{found[0]['id']}/", body))
        if fields := _overwrites(found[0], body):
            changes.append(f"{title}: {'; '.join(fields)}")
        if not found[0]["enabled"]:
            print(f"    The NetBox permission {title!r} is switched off and stays off", flush=True)
    if changes and in_use():
        agreed("What the jobs may do in NetBox", changes)
    for method, path, body in put:
        api.call(method, path, body)


def poller():
    if not stored("netdisco-admin"):
        script("foundation.sh", "admin", "netdisco")
        settings.set(NETDISCO_PORTS_OFF="1")
    elif not settings.get("NETDISCO_PORTS_OFF"):
        # An older version gave it the right to switch ports, which nothing here uses. Once: later it is somebody's decision.
        script("foundation.sh", "admin", "netdisco-ports-off")
        settings.set(NETDISCO_PORTS_OFF="1")


def _deploy_key(name, comment):
    """A key Oxidized writes to a repository with. Emptying its file is how it is replaced."""
    key, made = OXIDIZED / name, OXIDIZED / f"{name}.new"
    public = OXIDIZED / f"{name}.pub"
    if not key.exists() or not key.stat().st_size:
        made.unlink(missing_ok=True)
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", made)
        public.unlink(missing_ok=True)
        save(key, made.read_text())  # in place: it is mounted in Oxidized
        made.unlink()
        (OXIDIZED / f"{name}.new.pub").unlink()
    if not public.exists():
        save(public, run("ssh-keygen", "-y", "-f", key))


def keys():
    """Encryption key of the configuration archive, and the key Oxidized and the backup jobs write to it with."""
    if not stored("archive-age.key"):
        save(ADMIN / "archive-age.key", str(pyrage.x25519.Identity.generate()) + "\n")
        save(ADMIN / "archive-age.pub", "")
    if not stored("archive-age.pub"):
        identity = pyrage.x25519.Identity.from_str(stored("archive-age.key"))
        save(ADMIN / "archive-age.pub", str(identity.to_public()) + "\n")
    OXIDIZED.mkdir(mode=0o700, parents=True, exist_ok=True)
    _deploy_key("git-key", "config-archive")
    # Compose needs every file; empty means "not set yet" to Oxidized.
    for name in ("device-user", "device-password", "observed-key", "known-hosts", "cloudvision"):
        if not (OXIDIZED / name).exists():
            save(OXIDIZED / name, "")
    if not (OXIDIZED / "known-hosts").read_text().startswith("gitea "):
        key = inside("gitea", "cat", "/data/ssh/ssh_host_ed25519_key.pub").split()[:2]
        rest = (OXIDIZED / "known-hosts").read_text()
        save(OXIDIZED / "known-hosts", f"gitea {' '.join(key)}\n{rest}")
    api, repo = gitea(), "/repos/network/config-archive/keys"
    public = (OXIDIZED / "git-key.pub").read_text().split()
    there = api.call("GET", repo)
    if not any(k["key"].split()[1] == public[1] for k in there):
        for old in (k for k in there if k["title"] == "backups"):  # the one this replaces
            api.call("DELETE", f"{repo}/{old['id']}")
        body = {"title": "backups", "key": " ".join(public[:2]), "read_only": False}
        api.call("POST", repo, body)
    recipients = settings.get("AGE_RECIPIENTS")
    if not recipients:
        settings.set(AGE_RECIPIENTS=stored("archive-age.pub"))
    elif stored("archive-age.pub") not in recipients.split():
        print(
            "    AGE_RECIPIENTS does not name this platform's own key, so it cannot read the configurations it saves",
            flush=True,
        )


# Where the jobs find their NetBox logins, and the accounts `inventory` made for them.
NETBOX_LOGINS = {
    "netbox/read": "netops-read",
    "netbox/write": "netops-write",
    "netbox/journal": "netops-journal",
    "agreed/write": "netops-agreed",
}


def vault():
    """OpenBao: create, open, policies, and the logins the platform itself needs."""
    store = Vault()
    store.initialize()
    script("openbao.sh", "policies")
    roles = {}
    for role in PROJECTS:
        base = f"auth/approle/role/netops-{role}/"
        roles[role] = store.bao("read", "-field=role_id", base + "role-id").strip()
    save(TFVARS, _tfvars(bao_role_ids=roles))
    # Only what is missing: running setup again must not end the logins jobs are using.
    for path, name in NETBOX_LOGINS.items():
        if not store.get(path):
            login = _netbox_token(name, password(name))
            store.put(path, url="https://netbox.netops.internal", token=login)
    if not store.get("netdisco/read"):
        dsn = f"postgresql://tracker:{settings.get('TRACKER_DB')}@postgres/netdisco"
        store.put("netdisco/read", dsn=dsn)
    if not store.get("netdisco/queue"):
        script(
            "openbao.sh",
            "netdisco-queue",
            env={"NETDISCO_URL": "https://netdisco.netops.internal"},
        )
    archive = {
        "remote": settings.get("BACKUP_REMOTE"),
        "recipients": settings.get("AGE_RECIPIENTS"),
        "git_key": (OXIDIZED / "git-key").read_text(),
        "known_hosts": (OXIDIZED / "known-hosts").read_text().splitlines()[0] + "\n",
    }
    for path, more in (
        ("archive/write", {}),
        ("archive/read", {"age_identity": stored("archive-age.key")}),
    ):
        if not (entry := store.get(path)):
            store.put(path, **archive, **more)
        elif entry.get("remote") == archive["remote"] and entry.get("git_key") != archive["git_key"]:
            store.put(path, **entry | {"git_key": archive["git_key"]})  # Gitea has only the new one


def _tfvars(**values):
    """setup.tfvars.json with these values changed (gitops/semaphore/variables.tf)."""
    old = json.loads(TFVARS.read_text()) if TFVARS.exists() else {}
    return json.dumps(old | values, indent=2) + "\n"


RECURRING = """# The recurring jobs that run (names from automation/catalog.yml, which has their times). Every other one waits for a
# person. After a merge: sh setup.sh apply
"""


def schedules(names, known=(), say=lambda text: None):
    """Have these catalog schedules turned on, and every other one of `known` off: a setting, so it counts once somebody else
    approved it. One that is not among them stays as it is: a person turned it on (docs/connectors.md, Publish the job)."""
    from .services import publish

    text = yours.setting(upkeep.SCHEDULES)
    on = upkeep.schedules(text or None)
    wanted = {*names, *on} - (set(known) - set(names))
    if not text or wanted != set(on):
        text = RECURRING + yaml.safe_dump({"schedules": sorted(wanted)}, default_flow_style=None)
    publish({upkeep.SCHEDULES: text}, "Recurring jobs", say)
    _controller(_beyond_schedules)


def _beyond_schedules(what, changes):
    """The schedules were approved just now, as a setting; anything else somebody has to see first."""
    if others := [one for one in changes if not one.startswith("# semaphoreui_project_schedule.")]:
        agreed(what, others)


def _controller(agree=agreed):
    """Semaphore's objects as the files say. What an older version noted about schedules ends with the file for them:
    without that file later on, none runs."""
    if (ROOT / upkeep.SCHEDULES).exists() and TFVARS.exists():
        noted = json.loads(TFVARS.read_text())
        if noted.pop("schedules", None) is not None:
            save(TFVARS, json.dumps(noted, indent=2) + "\n")
    reviewed("semaphore-objects.sh", agree)


def _recurring_in_git():
    """An older version turned jobs on without a file in Git. They go on; the list is proposed once, as it is."""
    if (ROOT / upkeep.SCHEDULES).exists() or not (on := upkeep.schedules()):
        return
    text = RECURRING + yaml.safe_dump({"schedules": sorted(on)}, default_flow_style=None)
    try:
        if yours.setting(upkeep.SCHEDULES):
            return
        number = yours.offer({upkeep.SCHEDULES: text}, "Recurring jobs that run already")
    except Stopped as problem:  # the installation is complete without it
        print(f"    The list of recurring jobs is not in Git yet: {problem}", flush=True)
        return
    if number:
        print(
            f"    Proposal {number} in the settings repository lists the recurring jobs that run. Somebody else approves it; "
            "nothing changes by it",
            flush=True,
        )


def _notes(said):
    """What a script left alone or found switched off."""
    for line in dict.fromkeys(said.splitlines()):
        if line.startswith("note: "):
            print("   ", line.removeprefix("note: "), flush=True)


def config_views():
    """The observed-state repository and NetBox's view of it and of the standard."""
    # Until this was noted, everybody who might see a data source in NetBox could read this token there.
    # Noted before there is a new one: an installation that was cut off after this keeps the token it made.
    if not settings.get("OBSERVED_TOKEN_RENEWED"):
        save(ADMIN / "gitea-token-observed", "")  # the script makes a new one
        settings.set(OBSERVED_TOKEN_RENEWED="1")
    _notes(script("review-setup.sh"))
    store = Vault()
    token = stored("gitea-token-observed")
    login = store.get("observed/read")
    if not login or login.get("token") != token:
        _only_token(
            "netops-observer", token
        )  # first: cut off between the two, the next run does both again
        store.put("observed/read", **{"url": "https://gitea.netops.internal", **login, "token": token})
    if not stored("gitea-token-proposer"):
        # May push branches, so that a form in NetBox can propose a change. main is protected (gitops/gitea).
        _gitea_user("netops-proposer", "--random-password")
        path = f"/repos/{yours.REPOSITORY}/collaborators/netops-proposer"
        gitea().call("PUT", path, {"permission": "write"})
        save(ADMIN / "gitea-token-proposer", _gitea_token("netops-proposer", "write:repository"))
        _only_token("netops-proposer", stored("gitea-token-proposer"))
    yours.tell_jobs()


def jobs():
    """Semaphore: NetBox's service account, every job from the catalog, and the two logins each project needs."""
    if not (STATE / "netbox-secrets" / "semaphore-token").read_text().strip():
        script("push-setup.sh")
    _controller()
    ready = ADMIN / "semaphore-logins"
    have = ready.read_text().splitlines() if ready.exists() else []
    if missing := [project for project in PROJECTS.values() if project not in have]:
        for project in missing:
            Jobs().set_git_login(project, stored("gitea-token-read"))
        _only_token("semaphore", stored("gitea-token-read"))
        renew()
        save(ready, "\n".join(PROJECTS.values()) + "\n")


def _netbox_play(*args):
    """automation/netbox-objects.yml: what it printed."""
    env = {
        "NETBOX_URL": "http://netbox:8080",
        "NETBOX_TOKEN": stored("netbox-token"),
        "SEMAPHORE_URL": web("semaphore"),
        "OBSERVED_URL": web("gitea") + "/network/observed-state",
    }

    flags = [part for key in env for part in ("-e", key)]
    return compose(
        *("run", "--rm", "--no-deps", "-T", *flags, "-v", f"{ROOT}:/repo:ro", "-w", "/repo"),
        *("--user", "semaphore", "--entrypoint", "ansible-playbook", "runner"),
        *("-i", "localhost,", "automation/netbox-objects.yml", *args),
        env=env,
    )


def _elsewhere(url):
    """A link without the name or number of the server it leads to."""
    parts = urlsplit(url)
    return parts._replace(netloc=f":{parts.port}")


def netbox_plan(moved=False):
    """{"digest": its number, "adds": how many objects are missing, "changes": what of those that are there would be
    different, a line for each}; {} when NetBox has everything. `moved`: somebody just gave the server another name, so a link
    that differs in nothing else is what they asked for."""
    said = _netbox_play()
    digest = said.split("approval=", 1)[1][:64]
    rows = json.loads(base64.b64decode(re.search(r"differences=([A-Za-z0-9+/=]+)", said)[1]))
    if not rows:
        return {}
    for row in rows if moved else []:
        was, now = row["before"].get("link_url"), row["after"].get("link_url")
        if was and now and _elsewhere(was) == _elsewhere(now):
            row["before"]["link_url"] = now
    lines = [
        f"{row['name']}: {'; '.join(fields)}"
        for row in rows
        if row["before"].get("state") != "absent"
        and (fields := _overwrites(row["before"], row["after"]))
    ]
    new = [row for row in rows if row["before"].get("state") == "absent"]
    return {"digest": digest, "adds": len(new), "changes": lines}


def netbox_objects(moved=False):
    """Custom fields, links and tags; the standard; what each group may do; who may merge."""
    if plan := netbox_plan(moved):
        if in_use() and plan["changes"]:
            agreed("Fields, links, tags and templates in NetBox", plan["changes"])
        _netbox_play("-e", "approval=" + plan["digest"])
    # Also what else in NetBox has a say in the values.
    _notes("\n".join(_settled("standards-objects.sh", "The configuration standard in NetBox")))
    _people()
    reviewed("gitea-objects.sh")


def _settled(name, what):
    """What a script said each time its plan was carried out, until it plans nothing more. Never returns while NetBox still
    differs from the files."""
    said = []
    # Some things appear one plan after others: a permission after its group, a config context after its platform.
    for _ in range(3):
        said.append(reviewed(name))
        if "Plan sha256" not in said[-1]:
            return said
    said.append(script(name, "plan"))
    if "Plan sha256" in said[-1]:
        raise Stopped(
            f"{what} still differs from the files after three rounds. See what keeps changing: sh automation/{name} plan"
        )
    return said


def _people():
    """NetBox groups, permissions and members as the files say."""
    return _settled("netbox-access.sh", "Who may do what in NetBox")[-1]


def _no_changes():
    if yours.edited():
        raise Stopped(
            "This folder has changes that are not committed. Commit or discard them (git status)."
        )


def merged():
    """This folder as it is in the platform's Git now. The merge was the review. True when settings that are merged have not
    come that far."""
    _no_changes()
    _git_admin()
    follow()
    if waits := yours.pending():
        print(
            "Some merged settings are not in this: they still need the second approval, of settings/main in "
            f"{BLUEPRINT}. The platform merges it then. Give this command again afterwards.",
            flush=True,
        )
    return waits


def access():
    """automation/access.yml as merged, applied to Semaphore, NetBox and Gitea."""
    waits = merged()
    # Each is tried even when another fails: a removed person must not keep NetBox roles because Semaphore refused its
    # plan, or the reverse.
    failed, notes = [], []
    for where, apply in (
        ("Semaphore", lambda: reviewed("semaphore-objects.sh")),
        ("NetBox", _people),
        ("Gitea", lambda: reviewed("gitea-objects.sh")),
    ):
        try:
            said = apply().splitlines()
        except Stopped as problem:
            failed.append(f"{where} access was NOT brought up to date:\n{problem}")
            continue
        failed += [line.removeprefix("missing: ") for line in said if line.startswith("missing: ")]
        notes += [line.removeprefix("note: ") for line in said if line.startswith("note: ")]
    for note in notes:
        print(note)
    if failed:
        raise Stopped(
            "\n\n".join(failed)
            + "\n\nEverything else is as the list says. Fix what is named above, then run this again."
        )
    people = yaml.safe_load((ROOT / "automation" / "access.yml").read_text(encoding="utf-8"))["people"]
    for name, roles in people.items():
        print(f"{name}: {roles['operator']} prepares and plans", end="")
        print(f", {roles['privileged']} approves and pushes" if roles.get("privileged") else "")
    print(f"{len(people)} people have access by this list.")
    if waits:
        raise Waiting(
            "The settings have a newer version that needs its second approval, of settings/main in "
            f"{BLUEPRINT}. Whoever was taken out in it still has access."
        )


def backups():
    """Oxidized joins once its keys exist; it waits until NetBox lists a switch. With it the syslog receiver, which starts a
    backup when a switch reports a change. They join once: one taken out of COMPOSE_PROFILES later stays out."""
    # INSTALLED: an installation made before BACKUPS_JOINED was recorded has had them already.
    if not (settings.get("BACKUPS_JOINED") or INSTALLED.exists()):
        profiles = settings.get("COMPOSE_PROFILES").split(",")
        joined = dict.fromkeys([*profiles, "oxidized", "syslog"])
        settings.set(COMPOSE_PROFILES=",".join(joined), BACKUPS_JOINED="1")
    _start("up")


def version():
    """The same version in this folder and in the platform's Git, which the jobs run: what only this folder has is proposed
    there like every change, and what was merged there comes here."""
    unpacked = not git("remote")
    if unpacked and yours.edited():  # over the old version, not pulled
        git("add", "-A", "--", ".", *(f":!{name}" for name in yours.DRAFTS))
        git("commit", "-q", "-m", "Update")
    _no_changes()
    if not _propose("HEAD", unpacked):
        with alone(wait=True):
            follow()


def _propose(commit, shipped, on=yours.CODE):
    """Have a version that the platform's Git does not have merged there, and follow. False when it has it."""
    made, own = yours.version(commit, shipped, on)
    if not made:
        return False
    print("New version:", git("log", "--oneline", "-n5", commit).strip(), sep="\n")
    if own:
        print(
            "\nIt also changed these files, of which you have your own in the settings repository. Yours stay. Look "
            "whether you want something of the new ones:\n  " + "\n  ".join(own)
        )
    yours.to_code(made, "version-main")
    merge(
        "version-main",
        made,
        "Version of this installation",
        lambda text: print("   ", text, flush=True),
        guard=_safe,
    )
    return True


@contextmanager
def _safe():
    """Around the merge of a new version: nothing else runs here, and there is a backup to go back to."""
    with alone(wait=True):
        if in_use():
            safeguard()
        yield


def _code(commit="HEAD"):
    """Which version of the platform's own files a commit has. Settings do not count: applying one is no upgrade."""
    files = filter(None, git("ls-tree", "-r", "-z", commit).split("\0"))
    ours = [file for file in files if not yours.YOURS.fullmatch(file.split("\t", 1)[1])]
    return sha256("\0".join(ours).encode()).hexdigest() + "\n"


def _installed(commit="HEAD"):
    """Whether a commit has the version whose installation was completed last."""
    if not INSTALLED.exists():
        return False
    known = INSTALLED.read_text()
    if (
        len(known.split()) == 5
    ):  # by an older version: deploy, tools, apps, packages, and gitops with settings
        folders = (f"{commit}:{name}" for name in ("deploy", "tools", "apps", "packages"))
        return git("rev-parse", "-q", *folders, check=False).split() == known.split()[:4]
    return known == _code(commit)


def waits():
    """Whether the files here are of a version that still waits for its approval, while the one before it runs. Whatever
    starts a service then would install it: unapproved, and before the backup that `rollback` goes back to."""
    return in_use() and not _installed() and _upgrade().get("target") != _code()


def _upgrade():
    """What safeguard() noted for the upgrade that is not finished yet, or {}."""
    return json.loads(UPGRADE.read_text()) if UPGRADE.exists() else {}


def safeguard(target=""):
    """Before a newer version touches anything: a backup to go back to (sh setup.sh rollback).

    One for each upgrade. Repeating an upgrade that stopped half way keeps the first one: by then the databases may be the
    new version's already. Until its installation has begun they are not, and going back to one of days ago would lose what
    people did since. `target`: _code() of the version whose installation begins now.
    """
    git("fetch", "-q", GITEA_REPO, "main")
    main = git("rev-parse", "FETCH_HEAD").strip()
    # What ran until now: the newest state of Git with the installed version. Later ones were merged and not installed.
    states = git("rev-list", "--first-parent", "-n200", main).split()
    previous = next(filter(_installed, states), "")
    noted, now = _upgrade(), datetime.now().astimezone()
    if "target" not in noted and (
        not noted
        or now - datetime.fromisoformat(noted["time"]) > timedelta(days=1)
        or (previous and (previous == main or previous != noted["previous"]))
    ):
        UPGRADE.unlink(missing_ok=True)
        print("Backing everything up first", flush=True)
        try:
            save(PREVIOUS, (previous or main) + "\n")
            noted = {"snapshot": backup(upgrade=True), "previous": previous or main}
        except Stopped as problem:
            raise Stopped(
                f"{problem}\n\nThe new version was not installed because its recovery backup failed. Fix the backup first."
            ) from None
        finally:
            PREVIOUS.unlink(missing_ok=True)
        noted["time"] = now.isoformat(timespec="seconds")
    if target:
        noted["target"] = target
    replace(UPGRADE, json.dumps(noted, indent=2) + "\n")


def _release_source():
    """The operator supplies the approved URL independently of the server's Git configuration."""
    url = os.environ.get("RELEASE_URL", "")
    if not work_host(url):
        raise Stopped("Set RELEASE_URL to the approved work Git URL (docs/server.md).")
    parts = urlsplit(url)
    if (
        parts.scheme not in ("https", "ssh")
        or (parts.scheme == "https" and parts.username is not None)
        or parts.password is not None
        or not parts.path.strip("/")
        or parts.query
        or parts.fragment
    ):
        raise Stopped("RELEASE_URL must be an HTTPS or ssh:// repository URL without secrets.")
    if (
        run("git", "remote").splitlines() != ["origin"]
        or run("git", "config", "--get-all", "remote.origin.url", check=False).splitlines() != [url]
        or run("git", "remote", "get-url", "--all", "origin").splitlines() != [url]
        or run("git", "remote", "get-url", "--push", "--all", "origin").splitlines() != [url]
    ):
        raise Stopped("Only origin is allowed; its fetch and push URLs must match RELEASE_URL.")
    if (
        run("git", "symbolic-ref", "-q", "HEAD", check=False).strip() != "refs/heads/main"
        or run("git", "config", "--get-all", "branch.main.remote", check=False).splitlines()
        != ["origin"]
        or run("git", "config", "--get-all", "branch.main.merge", check=False).splitlines()
        != ["refs/heads/main"]
        or run("git", "for-each-ref", "--format=%(upstream)", "refs/heads/main").strip()
        != "refs/remotes/origin/main"
    ):
        raise Stopped("Upgrade requires main tracking origin/main.")


def fetch():
    """Bring the work release into the platform's Git, and what was merged there into this folder. Nothing but main of the
    release repository is fetched."""
    _release_source()
    _no_changes()
    # Do not pass the platform administrator header to the independent release server.
    run(
        "git",
        "-c",
        "http.followRedirects=false",
        "fetch",
        "-q",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-write-fetch-head",
        "--refmap=",
        "origin",
        "refs/heads/main:refs/remotes/origin/main",
    )
    # What is here already and was not approved yet comes along. Proposed on its own, one that its checks refuse would
    # keep out the release that corrects it.
    here, _ = yours.version("HEAD")
    if not _propose("refs/remotes/origin/main", True, here or yours.CODE):
        version()
        print("The platform's Git has the newest version.")


STAGES = (
    ("Starting the services (the first time takes 10 to 20 minutes)", services),
    ("Git server", git_server),
    ("Check runner", check_runner),
    ("NetBox logins", inventory),
    ("Netdisco login", poller),
    ("Backup encryption", keys),
    ("Secrets store", vault),
    ("Configuration views", config_views),
    ("Jobs", jobs),
    ("NetBox fields, standard and permissions", netbox_objects),
    ("Backups", backups),
    ("Version in Git", version),
)


def _stages(stages, start=1):
    for number, (title, stage) in enumerate(stages, start):
        print(f"[{number}/{len(STAGES)}] {title}", flush=True)
        try:
            stage()
        except subprocess.TimeoutExpired as slow:
            raise Stopped(f"This took longer than {slow.timeout // 60:.0f} minutes") from None


def install():
    """False when this folder got another version from Git: that one has to go on (sh setup.sh install)."""
    STATE.mkdir(exist_ok=True)
    access = ROOT / "automation" / "access.yml"
    if not access.exists():
        shutil.copyfile(ROOT / "examples" / "access.yml", access)
    *stages, git_stage = STAGES
    if existing := in_use():
        # An older setup.sh brought this folder ahead of what runs. While that waits for its approval the upkeep looks
        # after the services with the Compose files here, which refuse to be read without every password they name.
        script("foundation.sh", "keys")
        # Oxidized does not start without the keys it had.
        if OXIDIZED.exists():
            _deploy_key("git-key", "config-archive")
            if settings.get("OBSERVED_REMOTE"):
                _deploy_key("observed-key", "oxidized-observed")
        before = _code()
        # The first step needs the platform's Git. If it is stopped, start it, but not in a version nobody approved yet.
        approved = _installed() or _upgrade().get("target") == before
        if approved and not git("ls-remote", GITEA_REPO, "refs/heads/main", check=False):
            with alone(wait=True):
                _stages([(STAGES[0][0], services)], 0)
        _git_admin()
        _stages([git_stage])
        if _code() != before:
            return False
    with alone(wait=True):
        if existing and not _installed():
            safeguard(_code())
        _stages(stages, 2 if existing else 1)
        compare_again()
    if not existing:
        _stages([git_stage], len(STAGES))
    replace(INSTALLED, _code())
    UPGRADE.unlink(missing_ok=True)
    _recurring_in_git()
    print(f"\nInstalled. NetBox: {web('netbox')}  (user admin)")
    print("Every address and login: sh automation/foundation.sh logins")
    print(
        f"To avoid the browser's certificate warning, trust {FOUNDATION / 'caddy-root.crt'} on your PC."
    )
    return True
