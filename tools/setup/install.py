"""Everything between "Docker runs" and "an operator can sign in": accounts, repositories, secrets, jobs.

Every stage looks at what is there and adds what is missing, so running it again repairs and never resets. The order
matters: a stage uses what the ones above it made.
"""

import os
import secrets as random
import shutil
import subprocess

import pyrage
import yaml

from tools.access import PROJECTS

from . import yours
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
    check_state,
    compose,
    follow,
    git,
    gitea,
    inside,
    merge,
    netbox,
    password,
    reviewed,
    run,
    save,
    script,
    settings,
    stored,
    web,
)
from .upkeep import PREVIOUS, alone, backup, renew

OXIDIZED = STATE / "oxidized" / "secrets"
TFVARS = STATE / "gitops" / "setup.tfvars.json"
INSTALLED = STATE / "installed"
# What the two NetBox service logins may touch. Writing never includes deleting, people, tokens, or the templates and
# contexts configurations are rendered from.
WRITES = {"dcim", "ipam", "circuits", "tenancy", "vpn", "wireless", "extras"}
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


def git_server():
    """Gitea: administrator, organization, repositories, and this checkout as network/blueprint."""
    if made := _gitea_user("bootstrap", "--admin", "--random-password"):
        save(ADMIN / "gitea-bootstrap", made.split("password is '", 1)[1].split("'", 1)[0] + "\n")
        save(ADMIN / "gitea-token-admin", "")
    if not stored("gitea-token-admin"):
        save(ADMIN / "gitea-token-admin", _gitea_token("bootstrap", "all"))
    api = gitea()
    if api.call("GET", "/orgs/network", missing=True) is None:
        api.call("POST", "/orgs", {"username": "network", "visibility": "private"})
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
        if not (ROOT / ".git").exists():
            git("init", "-q", "-b", "main")
        if git("status", "--porcelain"):
            git("add", "-A")
            git("commit", "-q", "-m", "Settings of this installation")
        git("push", "-q", GITEA_REPO, "HEAD:refs/heads/main")
    names = git("ls-files", "-z", "--", *yours.SEED).split("\0")
    yours.start({name: (ROOT / name).read_text(encoding="utf-8") for name in names if name})


NETBOX_ADMIN = """
import os
from users.models import User
if not User.objects.filter(username="admin").exists():
    User.objects.create_superuser("admin", "admin@netops.internal", os.environ["PASSWORD"])
"""


def _netbox_token(user, secret):
    made = Http("http://127.0.0.1:8081/api/", name="NetBox").call(
        "POST",
        "users/tokens/provision/",
        {"username": user, "password": secret, "write_enabled": True, "version": 2},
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
        "netops-read": [("NetOps jobs: read", ["view"], kinds - {"users.token"})],
        "netops-write": [
            ("NetOps jobs: read", ["view"], kinds - {"users.token"}),
            ("NetOps jobs: write", ["add", "change"], writes),
        ],
        # The port actions, which nobody approves: they see ports and note in the journal what they did.
        "netops-journal": [
            ("NetOps actions: see ports", ["view"], {"dcim.device", "dcim.interface"}),
            ("NetOps actions: journal", ["view", "add"], {"extras.journalentry"}),
        ],
        "netops-flows": [("NetOps jobs: read", ["view"], kinds - {"users.token"})],
    }
    ids = {}
    for name in grants:
        found = api.call("GET", f"users/users/?username={name}")["results"]
        if not found:
            body = {"username": name, "password": password(name)}
            found = [api.call("POST", "users/users/", body)]
        ids[name] = found[0]["id"]
    for title in {title for rows in grants.values() for title, _, _ in rows}:
        users = [ids[n] for n, rows in grants.items() if any(t == title for t, _, _ in rows)]
        actions, types = next((a, k) for rows in grants.values() for t, a, k in rows if t == title)
        body = {
            "name": title,
            "enabled": True,
            "users": users,
            "actions": actions,
            "object_types": sorted(types),
        }
        found = api.call("GET", "users/permissions/?name=" + title.replace(" ", "%20"))["results"]
        path = f"users/permissions/{found[0]['id']}/" if found else "users/permissions/"
        api.call("PATCH" if found else "POST", path, body)


def poller():
    if not stored("netdisco-admin"):
        script("foundation.sh", "admin", "netdisco")


def keys():
    """Encryption key of the configuration archive, and the key Oxidized and the backup jobs write to it with."""
    if not stored("archive-age.key"):
        identity = pyrage.x25519.Identity.generate()
        save(ADMIN / "archive-age.key", str(identity) + "\n")
        save(ADMIN / "archive-age.pub", str(identity.to_public()) + "\n")
    OXIDIZED.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not (OXIDIZED / "git-key").exists():
        run(
            "ssh-keygen",
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "config-archive",
            "-f",
            OXIDIZED / "git-key",
        )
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
    if not any(k["key"].split()[1] == public[1] for k in api.call("GET", repo)):
        body = {"title": "backups", "key": " ".join(public[:2]), "read_only": False}
        api.call("POST", repo, body)
    settings.set(AGE_RECIPIENTS=stored("archive-age.pub"))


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
    for name in ("read", "write", "journal"):
        if not store.get(f"netbox/{name}"):
            login = _netbox_token(f"netops-{name}", password(f"netops-{name}"))
            store.put(f"netbox/{name}", url="https://netbox.netops.internal", token=login)
    if not store.get("netdisco/read"):
        dsn = f"postgresql://tracker:{settings.get('TRACKER_DB')}@postgres/netdisco"
        store.put("netdisco/read", dsn=dsn)
    if not store.get("netdisco/queue"):
        script(
            "openbao.sh",
            "netdisco-queue",
            env={"NETDISCO_URL": "https://netdisco.netops.internal"},
        )
    if not store.get("archive/write"):
        archive = {
            "remote": settings.get("BACKUP_REMOTE"),
            "recipients": stored("archive-age.pub"),
            "git_key": (OXIDIZED / "git-key").read_text(),
            "known_hosts": (OXIDIZED / "known-hosts").read_text().splitlines()[0] + "\n",
        }
        store.put("archive/write", **archive)
        store.put("archive/read", **archive, age_identity=stored("archive-age.key"))


def _tfvars(**values):
    """setup.tfvars.json with these values changed (gitops/semaphore/variables.tf)."""
    import json

    old = json.loads(TFVARS.read_text()) if TFVARS.exists() else {}
    return json.dumps(old | values, indent=2) + "\n"


def schedules(names):
    """Turn exactly these catalog schedules on."""
    save(TFVARS, _tfvars(schedules=sorted(names)))
    reviewed("semaphore-objects.sh")


def config_views():
    """The observed-state repository and NetBox's view of it and of the standard."""
    script("review-setup.sh")
    store = Vault()
    if not store.get("observed/read"):
        token = stored("gitea-token-observed")
        store.put("observed/read", url="https://gitea.netops.internal", token=token)
    if not stored("gitea-token-proposer"):
        # May push branches, so that a form in NetBox can propose a change. main is protected (gitops/gitea).
        _gitea_user("netops-proposer", "--random-password")
        path = f"/repos/{yours.REPOSITORY}/collaborators/netops-proposer"
        gitea().call("PUT", path, {"permission": "write"})
        save(ADMIN / "gitea-token-proposer", _gitea_token("netops-proposer", "write:repository"))
    yours.tell_jobs()


def jobs():
    """Semaphore: NetBox's service account, every job from the catalog, and the two logins each project needs."""
    if not (STATE / "netbox-secrets" / "semaphore-token").read_text().strip():
        script("push-setup.sh")
    reviewed("semaphore-objects.sh")
    ready = ADMIN / "semaphore-logins"
    have = ready.read_text().splitlines() if ready.exists() else []
    if missing := [project for project in PROJECTS.values() if project not in have]:
        for project in missing:
            Jobs().set_git_login(project, stored("gitea-token-read"))
        renew()
        save(ready, "\n".join(PROJECTS.values()) + "\n")


def netbox_objects():
    """Custom fields, links and tags; the standard; what each group may do; who may merge."""
    env = {
        "NETBOX_URL": "http://netbox:8080",
        "NETBOX_TOKEN": stored("netbox-token"),
        "SEMAPHORE_URL": web("semaphore"),
        "OBSERVED_URL": web("gitea") + "/network/observed-state",
    }

    def play(*args):
        flags = [part for key in env for part in ("-e", key)]
        return compose(
            *("run", "--rm", "--no-deps", "-T", *flags, "-v", f"{ROOT}:/repo:ro", "-w", "/repo"),
            *("--entrypoint", "ansible-playbook", "runner", "-i", "localhost,"),
            *("automation/netbox-objects.yml", *args),
            env=env,
        )

    digest = play().split("approval=", 1)[1][:64]
    play("-e", "approval=" + digest)
    reviewed("standards-objects.sh")
    _people()
    reviewed("gitea-objects.sh")


def _people():
    # Permissions appear one plan after the groups they belong to.
    for _ in range(3):
        if "Plan sha256" not in reviewed("netbox-access.sh"):
            break


def merged():
    """This folder as it is in the platform's Git now. The merge was the review."""
    if git("status", "--porcelain"):
        raise Stopped(
            "This folder has changes that are not committed. Commit or discard them (git status)."
        )
    follow()


def access():
    """automation/access.yml as merged, applied to Semaphore and NetBox."""
    merged()
    reviewed("semaphore-objects.sh")
    _people()
    people = yaml.safe_load((ROOT / "automation" / "access.yml").read_text(encoding="utf-8"))["people"]
    for name, roles in people.items():
        print(f"{name}: {roles['operator']} prepares and plans", end="")
        print(f", {roles['privileged']} approves and pushes" if roles.get("privileged") else "")
    print(f"{len(people)} people have access; nobody else.")


def backups():
    """Oxidized joins once its keys exist; it waits until NetBox lists a switch. With it the syslog receiver, which starts a
    backup when a switch reports a change."""
    profiles = settings.get("COMPOSE_PROFILES").split(",")
    if missing := [name for name in ("oxidized", "syslog") if name not in profiles]:
        settings.set(COMPOSE_PROFILES=",".join([*profiles, *missing]))
    _start("up")


def version():
    """A newer version of this checkout goes into Git like every change: the jobs run what Git has, not these files."""
    if git("status", "--porcelain"):
        if git("remote"):
            raise Stopped(
                "This folder has changes that are not committed. Commit or discard them (git status)."
            )
        # Unpacked over the old version, not pulled.
        git("add", "-A")
        git("commit", "-q", "-m", "Update")
        yours.released("HEAD")
    git("fetch", "-q", GITEA_REPO, "main")
    if not git("diff", "--name-only", "FETCH_HEAD", "HEAD"):
        return
    if git("rev-list", "-n1", "HEAD..FETCH_HEAD"):
        git("merge", "-q", "--no-edit", "FETCH_HEAD")
    if check_state(git("rev-parse", "HEAD").strip()) not in ("pending", "success"):
        # A result belongs to a commit: only a new one is checked again.
        git("commit", "-q", "--allow-empty", "-m", "Check this version again")
    branch = "version-" + git("rev-parse", "--short", "HEAD").strip()
    git("push", "-q", "--force", GITEA_REPO, f"HEAD:refs/heads/{branch}")
    merge(branch, "Version of this installation", lambda text: print("   ", text, flush=True))


def _code():
    """Which version of the platform's own files this checkout has; settings do not count."""
    return git(
        "rev-parse", *(f"HEAD:{name}" for name in ("deploy", "tools", "apps", "packages", "gitops"))
    )


def safeguard():
    """Before a newer version touches anything: a backup to go back to (sh setup.sh rollback)."""
    if not (FOUNDATION / "initialized").exists() or not (ROOT / ".git").exists():
        return
    if INSTALLED.exists() and INSTALLED.read_text() == _code() and not git("status", "--porcelain"):
        return
    if os.environ.get("NETOPS_NO_BACKUP") == "1":
        return
    print("Backing everything up first", flush=True)
    try:
        # The files here are the new version already. What the platform runs is what its own Git has: `restore` goes there.
        git("fetch", "-q", GITEA_REPO, "main")
        save(PREVIOUS, git("rev-parse", "FETCH_HEAD"))
        backup()
    except Stopped as problem:
        raise Stopped(
            f"{problem}\n\nThe new version was not installed because the backup before it failed. To install without a "
            "way back: NETOPS_NO_BACKUP=1 sh setup.sh install"
        ) from None


def fetch():
    """The newest version from where this checkout came from, on top of this installation's own settings."""
    remote = git("remote").split()
    if not remote:
        raise Stopped(
            "This folder was not cloned, so there is nowhere to fetch from. Unpack the new version over it, then: "
            "sh setup.sh install"
        )
    if git("status", "--porcelain"):
        raise Stopped(
            "This folder has changes that are not committed. Commit or discard them (git status)."
        )
    before = git("rev-parse", "HEAD").strip()
    git("fetch", "-q", "origin" if "origin" in remote else remote[0])
    branch = git("rev-parse", "--abbrev-ref", "HEAD@{upstream}", check=False).strip() or "origin/main"
    if not git("rev-list", "-n1", f"HEAD..{branch}"):
        print("This is the newest version already.")
        return
    try:
        git("merge", "-q", "--no-edit", branch)
    except Stopped as problem:
        both = git("diff", "--name-only", "--diff-filter=U").split()
        if not both:
            raise Stopped(
                f"Nothing was changed. Git could not add the new version:\n{problem}"
            ) from None
        if code := [name for name in both if not yours.YOURS.fullmatch(name)]:
            git("merge", "--abort")
            raise Stopped(
                "Nothing was changed: these files were edited here and in the new version. Merge them by hand "
                f"(git merge {branch}), then sh setup.sh install:\n  " + "\n  ".join(code)
            ) from None
        # Settings: the ones of this installation count.
        for name in both:
            if git("ls-tree", "--name-only", "HEAD", "--", name):
                git("checkout", "--ours", "--", name)
                git("add", "--", name)
            else:
                git("rm", "-q", "--", name)
        git("commit", "-q", "--no-edit")
    yours.released(branch)
    print("Fetched:", git("log", "--oneline", "-n5", f"{branch}").strip(), sep="\n")
    changed = git("diff", "--name-only", f"{before}...{branch}").split()
    if own := yours.overridden(name for name in changed if yours.YOURS.fullmatch(name)):
        print(
            "\nThe new version also changed these files, of which you have your own in the settings repository. Yours "
            "stay. Look whether you want something of the new ones:\n  " + "\n  ".join(own)
        )


STAGES = (
    ("Starting the services (the first time takes 10 to 20 minutes)", services),
    ("Git server", git_server),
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


def install():
    STATE.mkdir(exist_ok=True)
    access = ROOT / "automation" / "access.yml"
    if not access.exists():
        shutil.copyfile(ROOT / "examples" / "access.yml", access)
    with alone(wait=True):
        safeguard()
        for number, (title, stage) in enumerate(STAGES, 1):
            print(f"[{number}/{len(STAGES)}] {title}", flush=True)
            try:
                stage()
            except subprocess.TimeoutExpired as slow:
                raise Stopped(
                    f"took longer than {slow.timeout // 60:.0f} minutes; run sh setup.sh again"
                ) from None
    save(INSTALLED, _code())
    PREVIOUS.unlink(missing_ok=True)
    print(f"\nInstalled. NetBox: {web('netbox')}  (user admin)")
    print("Every address and login: sh automation/foundation.sh logins")
    print(
        f"To avoid the browser's certificate warning, trust {FOUNDATION / 'caddy-root.crt'} on your PC."
    )
