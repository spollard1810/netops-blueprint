"""Your settings have a repository of their own; this puts them on top of the platform's code (docs/settings.md).

    network/settings            only your files, under the same names as in the code. People, forms and the onboarding change
                                this, by pull request. It can live in a private repository on GitHub instead (connect).
    network/blueprint, main     the code with your settings on top. Jobs, NetBox and this folder read it; nobody edits it.

`sync` runs every minute (setup.sh, timer netops-settings): what was merged there is checked and merged here, and an open
proposal gets the result of the same checks as its status. A file you do not have comes from the code, so an upgrade can
neither overwrite nor clash with yours.
"""

import base64
import json
import re
import secrets
import time
from urllib.parse import urlsplit

import requests

from . import services
from .services import ADMIN, STATE, Http, Settings, Stopped, run, save, stored

REPOSITORY = "network/settings"
LOCAL = STATE / "settings.git"  # objects only: nobody works in it
NOTES = STATE / "settings.json"  # {commit of a proposal: the state it was told}
STATUS = "netops / check"
MAIN, CODE = "refs/settings/main", "refs/code/main"
YOURS = re.compile(
    r"inventory/.+|changes/.+|standards/.+|automation/access\.yml"
    r"|gitops/netbox/custom-fields\.yml|gitops/gitea/branches\.yml"
)
NOT_READ = re.compile(r"README\.md|\.gitignore|LICENSE|CODEOWNERS|\.github/.+|\.gitea/.+")
SEED = ("inventory/", "changes/", "standards/contexts/", "automation/access.yml")
README = """# Settings of this installation

Only what is yours: addresses, values, people. The platform puts these files on top of its own code within a few minutes after a merge.
Change them by pull request; the check `netops / check` says whether the platform accepts them.

| Folder | What |
|---|---|
| `inventory/` | which networks and devices, which field of SolarWinds means what, firmware, syslog rules |
| `standards/contexts/` | the values of your configuration standard: NTP, DNS, SNMP, TACACS+, banner |
| `automation/access.yml` | who may do what |

To change a template that came with the platform, put your copy here under the same name, for example
`standards/configlets/ios/ntp.j2`. The originals are in the repository `network/blueprint`. From then on yours counts, also after an
upgrade.
"""
settings = Settings()


class Gitea:
    """The platform's own Git server."""

    name, kind = "Gitea", "gitea"
    remote = f"http://127.0.0.1:3000/{REPOSITORY}.git"

    def __init__(self):
        self.http = services.gitea()
        self.login = f"bootstrap:{stored('gitea-token-admin')}"
        self.repository = REPOSITORY

    def call(self, method, path, body=None, **more):
        return self.http.call(method, f"/repos/{self.repository}{path}", body, **more)

    def pulls(self):
        """[(number, branch, commit)] of the open proposals."""
        rows = self.call("GET", "/pulls?state=open&limit=50&per_page=50") or []
        return [(row["number"], row["head"]["ref"], row["head"]["sha"]) for row in rows]

    def propose(self, branch, title):
        body = {"head": branch, "base": "main", "title": title, "body": services._who()}
        return self.call("POST", "/pulls", body)["number"]

    def tell(self, commit, state, text):
        body = {"state": state, "context": STATUS, "description": text[:140]}
        self.call("POST", f"/statuses/{commit}", body)

    def merge(self, number):
        body = {"Do": "merge", "delete_branch_after_merge": True}
        self.call("POST", f"/pulls/{number}/merge", body)


class GitHub(Gitea):
    """A private repository on github.com or a GitHub Enterprise server."""

    name, kind = "GitHub", "github"

    def __init__(self, url, token):
        parts = urlsplit(url.removesuffix(".git").rstrip("/"))
        if parts.scheme != "https" or not re.fullmatch(r"/[\w.-]+/[\w.-]+", parts.path):
            raise Stopped("Give the address like https://github.com/COMPANY/netops-settings")
        self.remote = f"https://{parts.netloc}{parts.path}.git"
        self.api = (
            "https://api.github.com"
            if parts.netloc == "github.com"
            else f"https://{parts.netloc}/api/v3"
        )
        self.repository, self.token = parts.path[1:], token
        self.login = f"x-access-token:{token}"
        self.http = Http(self.api, f"Bearer {token}", self.name)
        self.http.session.trust_env = True  # out of the house: through the company's proxy
        self.http.session.verify = "/etc/ssl/certs/ca-certificates.crt"

    def merge(self, number):
        self.call("PUT", f"/pulls/{number}/merge", {"merge_method": "merge"})

    def usable(self):
        """Stopped unless the repository is private and the token may write there."""
        about = self.call("GET", "", missing=True)
        if about is None:
            raise Stopped("GitHub does not show this repository to the token: wrong name, or no access")
        if not about.get("private"):
            raise Stopped(
                "This repository is public. Your addresses and names belong into a private one"
            )
        if not (about.get("permissions") or {}).get("push"):
            raise Stopped(
                "The token may only read: it needs Contents and Pull requests, both read and write"
            )


def home():
    """Where the settings live."""
    url = settings.get("SETTINGS_REMOTE") if settings.path.exists() else ""
    return GitHub(url, stored("github-token")) if url else Gitea()


def git(*args, host=None, data=None, env=None, check=True):
    """git in the platform's own object store, signed in to Gitea and to where the settings live."""
    if not LOCAL.exists():
        run("git", "init", "-q", "--bare", LOCAL)
    config = [
        ("user.name", "NetOps"),
        ("user.email", "setup@netops.internal"),
        *_login(services.GITEA_REPO, f"bootstrap:{stored('gitea-token-admin')}"),
        *(_login(host.remote, host.login) if host else []),
    ]
    access = {"GIT_CONFIG_COUNT": str(len(config)), "GIT_TERMINAL_PROMPT": "0"}
    for number, (key, value) in enumerate(config):
        access |= {f"GIT_CONFIG_KEY_{number}": key, f"GIT_CONFIG_VALUE_{number}": value}
    return run("git", "--git-dir", LOCAL, *args, data=data, env=access | (env or {}), check=check)


def _login(remote, login):
    if not remote.startswith("http"):
        return []
    at = "/".join(remote.split("/")[:3]) + "/"
    return [
        (f"http.{at}.extraHeader", "Authorization: Basic " + base64.b64encode(login.encode()).decode())
    ]


def tree(commit):
    return git("rev-parse", f"{commit}^{{tree}}").strip()


def listed(commit):
    """{path: (mode, object)}"""
    rows = filter(None, git("ls-tree", "-r", "-z", commit).split("\0"))
    pairs = (row.split("\t", 1) for row in rows)
    return {path: tuple(about.split()[::2]) for about, path in pairs}


def fetch(host):
    """The newest of both; False when the settings repository is still empty."""
    git("fetch", "-q", "--force", services.GITEA_REPO, f"+refs/heads/main:{CODE}")
    if not git("ls-remote", host.remote, "refs/heads/main", host=host).strip():
        return False
    git("fetch", "-q", host.remote, f"+refs/heads/main:{MAIN}", host=host)
    return True


def _written(base, files):
    """A tree: `base` with {path: (mode, object) or None to remove it}."""
    index = {"GIT_INDEX_FILE": str(LOCAL / f"index-{secrets.token_hex(4)}")}
    try:
        git("read-tree", base, env=index)
        lines = "".join(
            f"{mode} {item}\t{path}\0" if (mode, item) != (None, None) else f"0 {'0' * 40}\t{path}\0"
            for path, (mode, item) in ((p, v or (None, None)) for p, v in files.items())
        )
        git("update-index", "-z", "--index-info", env=index, data=lines)
        return git("write-tree", env=index).strip()
    finally:
        (LOCAL / index["GIT_INDEX_FILE"]).unlink(missing_ok=True)


def _last():
    """The settings that are in the code now, or "" when none were put there yet."""
    trailer = "%(trailers:key=Settings,valueonly,separator=)"
    return git("log", "-n1", "--grep=^Settings: ", f"--format={trailer}", CODE).strip()


def build(commit):
    """A commit on top of the code with these settings, or None when the code has them."""
    commit = git("rev-parse", commit).strip()
    yours = {path: item for path, item in listed(commit).items() if not NOT_READ.fullmatch(path)}
    if strange := sorted(path for path in yours if not YOURS.fullmatch(path)):
        raise Stopped(f"Not a setting, so it may not be here: {', '.join(strange[:5])}")
    if links := [path for path, (mode, _) in yours.items() if not mode.startswith("100")]:
        raise Stopped(f"Only plain files: {', '.join(links[:5])}")
    before = _last()
    if before and git("cat-file", "-t", before, check=False).strip() == "commit":
        shipped = listed(_shipped()) if _shipped() else {}
        for path in listed(before).keys() - yours.keys():
            if YOURS.fullmatch(path):
                yours[path] = shipped.get(path)  # taken back: the code's own file counts again
    made = _written(CODE, yours)
    if made == tree(CODE):
        return None
    message = f"Settings as of {commit[:10]}\n\nSettings: {commit}\n"
    return git("commit-tree", made, "-p", CODE, "-m", message).strip()


def _shipped():
    """The code as it was released, without anybody's settings (install.version keeps it)."""
    return git("for-each-ref", "--format=%(objectname)", "refs/code/shipped").strip()


def released(commit):
    """Remember this commit of the checkout as the code without settings."""
    git("--version")  # makes the store
    services.git("push", "-q", "--force", str(LOCAL), f"{commit}:refs/code/shipped")


def overridden(paths):
    """Which of these files of the code this installation has its own copy of."""
    host = home()
    return sorted(set(paths) & listed(MAIN).keys()) if fetch(host) else []


def _to_code(commit, branch):
    git("push", "-q", "--force", services.GITEA_REPO, f"{commit}:refs/heads/{branch}")


def _own(commit, files):
    """The settings at `commit` with {path: text}; the same commit when they have them."""
    if strange := [path for path in files if not YOURS.fullmatch(path)]:
        raise Stopped(f"Not a setting: {', '.join(strange)}")
    items = {
        path: ("100644", git("hash-object", "-w", "--stdin", data=text).strip())
        for path, text in files.items()
    }
    return _written(commit, items)


def publish(files, title, say=lambda text: None, timeout=1500):
    """Put settings files into Git like any change: proposal, checks, merge, then on top of the code.

    `files`: {path: text}. False when Git already has exactly these.
    """
    host = home()
    if not fetch(host):
        raise Stopped("The repository for the settings is empty: sh setup.sh install")
    made = _own(MAIN, files)
    if made == tree(MAIN):
        return False
    commit = git("commit-tree", made, "-p", MAIN, "-m", f"{title}\n\n{services._who()}").strip()
    branch = "setup-" + secrets.token_hex(4)
    git("push", "-q", host.remote, f"{commit}:refs/heads/{branch}", host=host)
    number = host.propose(branch, title)
    say(f"Proposal {number} in {host.repository} is open, waiting for its checks")
    pull = None
    if built := build(commit):
        _to_code(built, f"settings/{branch}")
        pull = services.checked(f"settings/{branch}", title, say, timeout)
    host.tell(commit, "success", "The platform accepts these settings")
    _merge(host, number, say, timeout)
    if pull:
        services.finish(pull, say, timeout)
    return True


def _merge(host, number, say, timeout):
    deadline, told = time.monotonic() + timeout, False
    while True:
        try:
            return host.merge(number)
        except Stopped as problem:
            if time.monotonic() > deadline or not re.search(
                r"approv|review|405|not allowed", str(problem), re.I
            ):
                raise
            if not told:
                say(f"Proposal {number} needs somebody's approval in {host.name}; waiting")
                told = True
            time.sleep(10)


def sync(say=lambda text: None):
    """What was merged goes on top of the code; open proposals learn whether they would work."""
    host = home()
    if not fetch(host):
        return
    if built := build(MAIN):
        _to_code(built, "settings/main")
        services.merge("settings/main", "Settings", say)
        fetch(host)
    notes = json.loads(NOTES.read_text()) if NOTES.exists() else {}
    git("fetch", "-q", "--prune", services.GITEA_REPO, "+refs/heads/settings/*:refs/checks/*")
    known = {}
    pulls = [
        pull for pull in host.pulls() if not pull[1].startswith("setup-")
    ]  # publish() sees to its own
    for number, branch, commit in pulls:
        state, text = notes.get(commit) or ("", "")
        if state in ("success", "failure"):
            known[commit] = [state, text]
            continue
        try:
            new = _proposal(host, number, branch, commit)
        except Stopped as problem:
            new = "failure", str(problem).splitlines()[0]
        if list(new) != [state, text]:
            host.tell(commit, *new)
            say(f"Proposal {number}: {new[0]}")
        known[commit] = list(new)
    save(NOTES, json.dumps(known, indent=2) + "\n")
    open_ = {branch for _, branch, _ in pulls} | {"main"}
    for ref in git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/checks").split():
        if ref not in open_ and not ref.startswith("setup-"):
            git("push", "-q", services.GITEA_REPO, f":refs/heads/settings/{ref}", check=False)


def _proposal(host, number, branch, commit):
    """(state, text) of one proposal; starts its checks the first time."""
    git("fetch", "-q", host.remote, f"+refs/heads/{branch}:refs/proposals/{number}", host=host)
    if git("rev-parse", f"refs/proposals/{number}").strip() != commit:
        return "pending", "Changed just now"
    ref = f"refs/checks/{branch}"
    trailer = "--format=%(trailers:key=Settings,valueonly,separator=)"
    started = git("log", "-n1", trailer, ref, check=False).strip()
    if started != commit:
        built = build(commit)
        if built is None:
            return "success", "Changes nothing on the platform"
        _to_code(built, f"settings/{branch}")
        return "pending", "The platform is checking these settings"
    state = services.check_state(git("rev-parse", ref).strip(), "push")
    if state == "pending":
        return state, "The platform is checking these settings"
    if state == "success":
        return state, "The platform accepts these settings"
    return (
        "failure",
        f"Refused; the reason is in the platform's Gitea, network/blueprint, branch settings/{branch}",
    )


# --- where they live ---------------------------------------------------------------------------------------------------


def start(files):
    """The first commit of an empty settings repository: {path: text}."""
    host = home()
    if fetch(host):
        return False
    empty = git("hash-object", "-t", "tree", "-w", "--stdin", data="").strip()
    items = {
        p: ("100644", git("hash-object", "-w", "--stdin", data=t).strip()) for p, t in files.items()
    }
    items["README.md"] = ("100644", git("hash-object", "-w", "--stdin", data=README).strip())
    commit = git("commit-tree", _written(empty, items), "-m", "Settings of this installation").strip()
    git("push", "-q", host.remote, f"{commit}:refs/heads/main", host=host)
    return True


def connect(url, token):
    """GitHub becomes the place of the settings, with their history."""
    new = GitHub(url, token)
    new.usable()
    old = home()
    fetch(old)
    theirs = git("ls-remote", new.remote, "refs/heads/main", host=new).split()
    if not theirs:
        git("push", "-q", new.remote, f"{MAIN}:refs/heads/main", host=new)
    else:
        git("fetch", "-q", new.remote, "refs/heads/main", host=new)
        if tree("FETCH_HEAD") != tree(MAIN):
            raise Stopped(
                "This repository has other files on main. Take an empty one, without README, licence or .gitignore"
            )
    save(ADMIN / "github-token", token + "\n")
    settings.set(SETTINGS_REMOTE=new.remote.removesuffix(".git"))
    tell_jobs()
    return new


def disconnect():
    """Back to the platform's own Gitea, with everything merged on GitHub meanwhile."""
    old = home()
    if old.kind == "gitea":
        return
    fetch(old)
    back = Gitea()
    git("push", "-q", "--force", back.remote, f"{MAIN}:refs/heads/main", host=back)
    settings.set(SETTINGS_REMOTE="")
    tell_jobs()


def tell_jobs():
    """The login a form in NetBox needs to make a proposal (job `template`)."""
    host = home()
    store = services.Vault()
    if host.kind == "github":
        store.put(
            "settings/propose",
            api=host.api,
            repository=host.repository,
            kind=host.kind,
            token=host.token,
        )
    elif (store.get("settings/propose") or {}).get("kind") != "gitea":
        token = stored("gitea-token-proposer")
        api = "https://gitea.netops.internal/api/v1"
        store.put("settings/propose", api=api, repository=REPOSITORY, kind="gitea", token=token)


def main(arguments):
    import getpass

    match arguments:
        case ["sync"]:
            sync(lambda text: print(text, flush=True))
        case ["github", "off"]:
            disconnect()
            print(f"The settings live in {REPOSITORY} in Gitea again.")
        case ["github", "status"]:
            host = home()
            print(f"{host.name}: {host.repository}. Open proposals: {len(host.pulls())}")
        case ["github", url]:
            print(
                "A fine-grained token for this one repository, with read and write for Contents, Pull requests and "
                "Commit statuses:"
            )
            try:
                host = connect(url, getpass.getpass("Token: ").strip())
            except requests.RequestException as problem:
                raise Stopped(f"GitHub does not answer: {type(problem).__name__}") from None
            print(
                f"The settings live in {host.repository} now. Protect main there and require the check `{STATUS}` "
                "(docs/settings.md)."
            )
