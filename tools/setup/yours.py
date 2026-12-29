"""Your settings have a repository of their own; this puts them on top of the platform's code (docs/settings.md).

    network/settings            only your files, under the same names as in the code. People, forms and the onboarding change
                                this, by pull request. It can live in a private repository on GitHub instead (connect).
    network/blueprint, main     the code with your settings on top. Jobs, NetBox and this folder read it; nobody edits it.

`sync` runs every minute (setup.sh, timer netops-settings): an open proposal gets the result of the checks as its status
and is merged once somebody else approved it; what is merged there goes on top of the code the same way. In Gitea nobody
else can merge (gitops/gitea/branches.yml), so it also merges what people propose in the code and in the flows. A file you
do not have comes from the code, so an upgrade can neither overwrite nor clash with yours.
"""

import base64
import json
import re
import secrets
from datetime import UTC, datetime
from itertools import count
from urllib.parse import urlsplit

import requests

from netops.branches import work_host

from . import services
from .services import ADMIN, STATE, Http, Settings, Stopped, run, save, stored

REPOSITORY = "network/settings"
FLOWS = "network/flows"  # what Node-RED runs (flows.py)
LOCAL = STATE / "settings.git"  # objects only: nobody works in it
SEEN = (
    STATE / "settings-sync.json"
)  # when sync last got through, and since when settings/main waits (upkeep.following)
NOTES = STATE / "settings.json"  # {commit of a proposal: the state it was told}
STATUS = "netops / check"
MAIN, CODE = "refs/settings/main", "refs/code/main"
NEXT = "refs/code/next"  # the newest version somebody wanted to install
SCOPE = "inventory/onboarding.yml"  # its management_networks are what Netdisco may poll
# What the onboarding (steps.py) writes into this checkout before it is published.
DRAFTS = (SCOPE, "inventory/mappings/solarwinds.yml")
YOURS = re.compile(
    r"inventory/.+|changes/.+|standards/.+|automation/access\.yml"
    r"|gitops/netbox/[^/]+\.yml|gitops/gitea/branches\.yml"
)
NOT_READ = re.compile(r"README\.md|\.gitignore|LICENSE|CODEOWNERS|\.github/.+|\.gitea/.+")
SEED = ("inventory/", "changes/", "standards/contexts/", "automation/access.yml")
README = """# Settings of this installation

Only what is yours: addresses, values, people. The platform puts these files on top of its own code after a merge.
Change them by pull request; the check `netops / check` says whether the platform accepts them, and somebody other than the
author approves. The platform then merges it and brings it to `network/blueprint` as the pull request `settings/main`, which is
approved the same way.

| Folder | What |
|---|---|
| `inventory/` | which networks and devices, which field of SolarWinds means what, which recurring jobs run, firmware, syslog rules |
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

    def __init__(self, repository=REPOSITORY):
        self.http = services.gitea()
        self.login = f"bootstrap:{stored('gitea-token-admin')}"
        self.repository = repository

    def call(self, method, path, body=None, **more):
        return self.http.call(method, f"/repos/{self.repository}{path}", body, **more)

    def pulls(self):
        """[(number, branch, commit)] of the open proposals for main."""
        rows = self.call("GET", "/pulls?state=open&limit=50&per_page=50", missing=True) or []
        return [
            (row["number"], row["head"]["ref"], row["head"]["sha"])
            for row in rows
            if row["base"]["ref"] == "main"
        ]

    def propose(self, branch, commit, title):
        body = {"head": branch, "base": "main", "title": title, "body": services._who()}
        return services.new_pull(self.call, body, commit)["number"]

    def tell(self, commit, state, text):
        body = {"state": state, "context": STATUS, "description": text[:140]}
        self.call("POST", f"/statuses/{commit}", body)

    def approved(self, number):
        """See services.gitea_approved."""
        return services.gitea_approved(self.call, number)

    def merge(self, number, head):
        # Whose change it is, also of one made in the browser: `_starter` reads it when these settings go on top of the code.
        by = services.starters(self.call, number) or [
            self.call("GET", f"/pulls/{number}")["user"]["login"]
        ]
        body = {
            "Do": "merge",
            "head_commit_id": head,
            "delete_branch_after_merge": True,
            "MergeMessageField": "\n".join(f"Started by: {name}" for name in by),
        }
        self.call("POST", f"/pulls/{number}/merge", body)


def _enterprise(url):
    message = (
        "Give a private GitHub Enterprise address like https://git.example.org/COMPANY/netops-settings"
    )
    if not work_host(url):
        raise Stopped(message)
    parts = urlsplit(url.rstrip("/").removesuffix(".git"))
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.query
        or parts.fragment
        or not re.fullmatch(r"/[\w-][\w.-]*/[\w-][\w.-]*", parts.path)
    ):
        raise Stopped(message)
    return parts


class GitHub(Gitea):
    """A private repository on a work-owned GitHub Enterprise server."""

    name, kind = "GitHub", "github"

    def __init__(self, url, token):
        parts = _enterprise(url)
        self.remote = f"https://{parts.netloc}{parts.path}.git"
        self.api = f"https://{parts.netloc}/api/v3"
        self.repository, self.token = parts.path[1:], token
        self.login = f"x-access-token:{token}"
        self.http = Http(self.api, f"Bearer {token}", self.name)
        # Through the web proxy of this server, but never with a login from ~/.netrc in place of this token.
        self.http.session.proxies = requests.utils.get_environ_proxies(self.api)
        self.http.session.max_redirects = 0
        self.http.session.verify = "/etc/ssl/certs/ca-certificates.crt"

    def approved(self, number):
        """See services.gitea_approved. GitHub lists every review, so only the latest verdict of each person counts."""
        if (pull := services.open_pull(self.call, number)) is None:
            return None
        head, authors, reviews = pull
        verdicts = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
        latest = {row["user"]["login"]: row for row in reviews if row["state"] in verdicts}
        if any(row["state"] == "CHANGES_REQUESTED" for row in latest.values()):
            return ""
        for login, row in latest.items():
            if (
                row["state"] == "APPROVED"
                and row["commit_id"] == head
                and services.another_person(authors, login)
            ):
                may = self.call("GET", f"/collaborators/{login}/permission")["permission"]
                if may in ("admin", "write"):
                    return head
        return ""

    def merge(self, number, head):
        self.call("PUT", f"/pulls/{number}/merge", {"merge_method": "merge", "sha": head})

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


def setting(path):
    """A settings file as merged last where the settings live, also when the platform does not have it yet; "" for none."""
    return git("show", f"{MAIN}:{path}", check=False) if fetch(home()) else ""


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
    """A commit on top of the code with these settings, or None when the code has them.

    The same settings on the same code give the same commit, so a later run keeps its checks and its approval.
    """
    commit = git("rev-parse", commit).strip()
    yours = {path: item for path, item in listed(commit).items() if not NOT_READ.fullmatch(path)}
    if strange := sorted(path for path in yours if not YOURS.fullmatch(path)):
        raise Stopped(f"Not a setting, so it may not be here: {', '.join(strange[:5])}")
    if links := [path for path, (mode, _) in yours.items() if not mode.startswith("100")]:
        raise Stopped(f"Only plain files: {', '.join(links[:5])}")
    before = _last()
    if before and git("cat-file", "-t", before, check=False).strip() == "commit":
        if back := {p for p in listed(before).keys() - yours.keys() if YOURS.fullmatch(p)}:
            shipped = listed(_shipped())
            for path in back:
                yours[path] = shipped.get(path)  # taken back: the code's own file counts again
    made = _written(CODE, yours)
    if made == tree(CODE):
        return None
    message = f"Settings as of {commit[:10]}\n\n{_starter(before, commit)}Settings: {commit}\n"
    # Dated by the newer of the two it is made of, never by the clock.
    date = git("log", "--no-walk", "-n1", "--format=%cI", commit, CODE).strip()
    dates = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    return git("commit-tree", made, "-p", CODE, "-m", message, env=dates).strip()


def _starter(before, commit):
    """Who may not approve these settings on their way into the code: whoever started the newest of the changes since
    `before`. Not everybody who changed something, or with two people nobody would be left; each of the other changes was
    approved by somebody else where the settings live. On GitHub people merge, and only what a form or setup.sh proposed has
    a name."""
    known = before and git("cat-file", "-t", before, check=False).strip() == "commit"
    since = f"{before}..{commit}" if known else commit
    newest = git("log", "-n1", "--first-parent", "--format=%H%n%B", since)
    names = services.STARTED.findall(newest)
    if newest and not names:  # not merged by the platform: from the commits of that change
        one = newest.split("\n")[0]
        merged = git("rev-parse", "-q", "--verify", f"{one}^1", check=False).strip()
        said = git("log", "--grep=^Started by: ", "--format=%B", f"{merged}..{one}" if merged else one)
        names = services.STARTED.findall(said)[:1]
    return "".join(f"Started by: {name}\n" for name in names) + "\n" if names else ""


def _shipped():
    """The code as it was released, without anybody's settings: what the last version() brought, or before the first one
    what this installation started with."""
    trailer = "%(trailers:key=Shipped,valueonly,separator=)"
    last = git("log", "-n1", "--grep=^Shipped: ", f"--format={trailer}", CODE).strip()
    if last := last or git("for-each-ref", "--format=%(objectname)", "refs/code/shipped").strip():
        return last
    # An installation from before this was noted: what was there when the first settings were put on top.
    first = git("log", "--reverse", "--grep=^Settings: ", "--format=%P", CODE).split()
    return first[0] if first else ""


def released(commit):
    """Remember this commit of the checkout as the code without settings."""
    git("--version")  # makes the store
    services.git("push", "-q", "--force", str(LOCAL), f"{commit}:refs/code/shipped")


def edited(folder=None):
    """What was changed in a checkout, this one or another, and is not committed. An unfinished onboarding does not count."""
    drafts = (f":!{name}" for name in DRAFTS)
    return services.git(
        "status", "--porcelain", "--untracked-files=all", "--", ".", *drafts, cwd=folder
    )


def version(candidate, shipped=False, on=CODE):
    """(commit that puts `candidate`, a commit of this checkout, on top of the code, files that stay yours); ("", []) when
    the code has it. `shipped`: it is a release as it was published, without anybody's settings. `on`: a commit that
    version() made and nobody merged yet; it comes along.

    This checkout does not change, so the version that runs here goes on until somebody approved the new one. The same
    two commits give the same result, so a later run keeps its checks and its approval.
    """
    own = {path for path in listed(MAIN) if YOURS.fullmatch(path)} if fetch(home()) else set()
    services.git("push", "-q", "--force", str(LOCAL), f"{candidate}:{NEXT}")
    if not git("rev-list", "-n1", f"{on}..{NEXT}"):
        return "", []
    if not git("merge-base", on, NEXT, check=False):
        raise Stopped(
            "Nothing was changed: this version has no history in common with the installed one"
        )
    # Exits with 1 when both sides changed the same place, and then names the files.
    merged = git(
        *("merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", on, NEXT), check=False
    )
    made, *both = merged.rstrip("\0").split("\0")
    if code := [name for name in both if not YOURS.fullmatch(name)]:
        raise Stopped(
            "Nothing was changed: resolve conflicting code through review in work Git before upgrading:\n  "
            + "\n  ".join(sorted(set(code)))
        )
    now = listed(on)
    made = _written(made, {name: now.get(name) for name in {*both, *own}})
    if made == tree(on):
        return "", []
    changed = git("diff", "--name-only", "-z", f"{CODE}...{NEXT}").split("\0")
    if begun := _begun(made, on, NEXT):
        return begun, sorted(own.intersection(changed))
    message = f"Version of this installation\n\nStarted by: {services.ask_proposer()}\n\n"
    if shipped:
        message += f"Shipped: {git('rev-parse', NEXT).strip()}\n"
    # Dated by the newer of the two it is made of, as in build().
    date = git("log", "--no-walk", "-n1", "--format=%cI", NEXT, on).strip()
    dates = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    for attempt in count(1):
        again = f"Check: {attempt}\n" if attempt > 1 else ""
        commit = git(
            *("commit-tree", made, "-p", on, "-p", NEXT, "-m", message + again), env=dates
        ).strip()
        # A result belongs to a commit: only a new one is checked again.
        if services.check_state(commit) not in ("failure", "error"):
            return commit, sorted(own.intersection(changed))


def _begun(made, *parents):
    """The commit with exactly this in the open proposal of a version, or "". Whoever goes on with it: it keeps its checks,
    its approval, and the person who started it."""
    if not any(branch == "version-main" for _, branch, _ in Gitea(services.BLUEPRINT).pulls()):
        return ""
    ref = "refs/proposals/version-main"
    git("fetch", "-q", "--force", services.GITEA_REPO, f"+refs/heads/version-main:{ref}")
    wanted = [made, *(git("rev-parse", parent).strip() for parent in parents)]
    for row in git("log", "--format=%H %T %P", f"{CODE}..{ref}").splitlines():
        commit, *about = row.split()
        if about == wanted and services.check_state(commit) not in ("failure", "error"):
            return commit
    return ""


def to_code(commit, branch):
    ref = f"refs/heads/{branch}"
    try:
        git("push", "-q", "--force", services.GITEA_REPO, f"{commit}:{ref}")
    except Stopped:
        # A person's step and the timer may push the same commit at the same moment. Gitea takes one of them.
        if git("ls-remote", services.GITEA_REPO, ref).split()[:1] != [commit]:
            raise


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

    `files`: {path: text}. False when Git already has exactly these. Somebody else approves the proposal, and then what
    it does to the platform; after services.Waiting the next run goes on with the same proposals.
    """
    host = home()
    if not fetch(host):
        raise Stopped("The repository for the settings is empty: sh setup.sh install")
    made = _own(MAIN, files)
    if made == tree(MAIN):
        _promote(host, say, timeout)  # an earlier run may have stopped before the platform had them
        return False
    number, branch, commit = _left_open(host, made) or _new_proposal(host, made, title)
    say(f"Proposal {number} in {host.repository} is open, waiting for its checks")
    if built := build(commit):
        to_code(built, f"settings/{branch}")
        what = f"proposal {number} (network/blueprint, branch settings/{branch})"
        services.wait_for_checks(built, what, "push", timeout)
    host.tell(commit, *_accepted(host, number, commit))
    _merge(host, number, commit, say, timeout)
    if built:
        git("push", "-q", services.GITEA_REPO, f":refs/heads/settings/{branch}", check=False)
    if not fetch(host):
        raise Stopped("The settings main branch disappeared; nothing was promoted")
    _promote(host, say, timeout)
    return True


def offer(files, title):
    """Propose settings files that are new and wait for nobody: sync has them checked, and merges them once somebody else
    approved. The number of the proposal; None when they are there or proposed already."""
    host = home()
    if not fetch(host) or (made := _own(MAIN, files)) == tree(MAIN):
        return None
    for number, branch, _ in host.pulls():
        ref = f"refs/proposals/{number}"
        git("fetch", "-q", host.remote, f"+refs/heads/{branch}:{ref}", host=host)
        if git("ls-tree", "--name-only", ref, "--", *files).strip():
            return None
    return _new_proposal(host, made, title)[0]


def _accepted(host, number, commit):
    """(state, text) for a proposal whose checks passed."""
    if not (names := ", ".join(services.starters(host.call, number))):
        return "success", "The platform accepts these settings"
    # On GitHub people merge, and it takes the platform's account for the author: the check it requires waits.
    waits = host.kind == "github" and host.approved(number) != commit
    return (
        "pending" if waits else "success",
        f"The platform accepts these settings. {names} started this: somebody else approves it",
    )


def _left_open(host, made):
    """(number, branch, commit) of a proposal an earlier run left open with exactly these files on the present settings;
    it keeps its approval."""
    wanted = [made, git("rev-parse", MAIN).strip()]
    for number, branch, _ in host.pulls():
        if branch.startswith("setup-"):
            ref = f"refs/proposals/{number}"
            git("fetch", "-q", host.remote, f"+refs/heads/{branch}:{ref}", host=host)
            commit, *about = git("log", "-n1", "--format=%H %T %P", ref).split()
            if about == wanted:
                return number, branch, commit
    return None


def _new_proposal(host, made, title):
    commit = git("commit-tree", made, "-p", MAIN, "-m", f"{title}\n\n{services._who()}").strip()
    branch = "setup-" + secrets.token_hex(4)
    git("push", "-q", host.remote, f"{commit}:refs/heads/{branch}", host=host)
    return host.propose(branch, commit, title), branch, commit


def _merge(host, number, commit, say, timeout):
    def approved():
        head = host.approved(number)
        if head and head != commit:
            raise Stopped(
                f"Proposal {number} in {host.repository} changed after it was checked; run this again"
            )
        return head

    def merge(head):
        if host.kind == "github":  # its required check waited for this approval
            host.tell(commit, "success", "The platform accepts these settings")
        host.merge(number, head)

    services.merge_reviewed(
        approved,
        merge,
        r"approv|review|405|not allowed|try again|head out of date|cannot lock ref",
        f"Proposal {number} in {host.name}",
        say,
        timeout,
    )


def _promote(host, say, patience):
    """Merged settings go on top of the code by one pull request, which somebody else than setup approves. `patience`:
    how long to wait for its checks, and then for that approval."""
    if built := build(MAIN):
        to_code(built, "settings/main")
        services.finish(
            services.checked("settings/main", built, "Settings", say, patience), say, patience
        )
        fetch(host)


def _scope():
    """Netdisco polls what the merged settings allow: also after a merge in the browser, or when restarting it failed."""
    raw = settings.get("NETDISCO_WITH_CONFIGURATION") if settings.path.exists() else ""
    if not raw:
        return
    merged = git("rev-parse", "--verify", "-q", f"{CODE}:{SCOPE}", check=False).strip()
    here = services.git("rev-parse", "--verify", "-q", f"HEAD:{SCOPE}", check=False).strip()
    # What the onboarding saved here and has not published yet stands until something else is merged.
    if merged == here and (not merged or services.git("status", "--porcelain", "--", SCOPE).strip()):
        found = json.loads(raw).get("discover_only") or []
    elif merged:
        copy = LOCAL / "onboarding.yml"
        save(copy, git("cat-file", "blob", merged))
        found = services.scope_of(copy)
    else:
        found = []  # a merge removed the file
    services.polling_scope(found)


def _merge_approved(host, number, commit, say):
    """Merges a checked proposal once somebody else approved it."""
    try:
        if host.approved(number) == commit:
            host.merge(number, commit)
            say(f"Merged pull request {number} in {host.repository}")
    except Stopped as problem:  # a conflict, or somebody wants changes: the pull request shows it too
        say(f"Pull request {number} in {host.repository} is approved and was not merged: {problem}")


def _others(say):
    """What people proposed in the code and in the flows. A new version and `settings/main` are merged by the run that made
    them, which has more to do then."""
    for host in (Gitea(services.BLUEPRINT), Gitea(FLOWS)):
        for number, branch, commit in host.pulls():
            if host.repository == services.BLUEPRINT and (
                branch.startswith(("version-", "settings/"))
                or services.check_state(commit) != "success"
            ):
                continue
            _merge_approved(host, number, commit, say)


def sync(say=lambda text: None):
    """What was merged goes on top of the code; open proposals learn whether they would work, and are merged when approved.

    It never waits, neither for checks nor for an approval: the next run looks again. Whoever gives a command meanwhile
    stands behind this one.
    """
    problems = []  # the rest goes on: one of the proposals may be the repair
    try:
        _others(say)
    except Stopped as problem:
        problems.append(str(problem))
    host = home()
    if not fetch(host):
        return
    try:
        _promote(host, say, 0)
    except services.Waiting as waiting:
        say(str(waiting))
    except Stopped as problem:
        problems.append(str(problem))
    from .install import _installed

    # While a newer version waits here for its approval, starting anything would start that version, and its database moves to a
    # network the running services are not on. The installer applies the networks itself.
    if _installed():
        try:
            _scope()
        except Stopped as problem:
            problems.append(str(problem))
    notes = noted(NOTES)
    git("fetch", "-q", "--prune", services.GITEA_REPO, "+refs/heads/settings/*:refs/checks/*")
    known = {}
    pulls = host.pulls()
    for number, branch, commit in pulls:
        state, text = notes.get(commit) or ("", "")
        # A reviewer can rerun a failed CI check on the same commit after a dependency outage.
        if state != "success":
            try:
                new = _proposal(host, number, branch, commit)
                if new[0] == "success":
                    new = _accepted(host, number, commit)
            except Stopped as problem:
                new = "failure", str(problem).splitlines()[0]
            if list(new) != [state, text]:
                host.tell(commit, *new)
                say(f"Proposal {number}: {new[0]}")
            state, text = new
        known[commit] = [state, text]
        # What counts is this run's own answer, not the status shown there. On GitHub people merge, by the rules set there.
        if state == "success" and host.kind == "gitea":
            _merge_approved(host, number, commit, say)
    services.replace(NOTES, json.dumps(known, indent=2) + "\n")
    open_ = {branch for _, branch, _ in pulls} | {"main"}
    for ref in git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/checks").split():
        if ref not in open_:
            git("push", "-q", services.GITEA_REPO, f":refs/heads/settings/{ref}", check=False)
    if problems:
        raise Stopped("\n\n".join(problems))


def pending():
    """Whether merged settings are not on top of the code yet."""
    return fetch(home()) and build(MAIN) is not None


def noted(path):
    """One of the two notes, {} when there is none or a full disk left half of it: both are only worked out again."""
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _watched(say):
    """sync, written down for the health page."""
    seen = noted(SEEN)
    sync(say)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    there = git("for-each-ref", "--format=%(refname)", MAIN).strip()
    waiting = there and build(MAIN) is not None
    said = {"done": now, "waiting": waiting and (seen.get("waiting") or now)}
    services.replace(SEEN, json.dumps(said) + "\n")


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
        to_code(built, f"settings/{branch}")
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
    from .migration import approved

    new = GitHub(url, token)
    approved("github", new.remote.removesuffix(".git"))
    new.usable()
    old = home()
    if not fetch(old):
        raise Stopped("No current settings main branch to copy; the settings repository is unchanged")
    theirs = git("ls-remote", new.remote, "refs/heads/main", host=new).split()
    if not theirs:
        git("push", "-q", new.remote, f"{MAIN}:refs/heads/main", host=new)
    else:
        git("fetch", "-q", new.remote, "refs/heads/main", host=new)
        if tree("FETCH_HEAD") != tree(MAIN):
            raise Stopped(
                "This repository has other files on main. Take an empty one, without README, licence or .gitignore"
            )
    rule = new.call("GET", "/branches/main/protection", missing=True) or {}
    reviews = rule.get("required_pull_request_reviews") or {}
    checks = rule.get("required_status_checks") or {}
    if not (
        reviews.get("required_approving_review_count", 0) >= 1
        and reviews.get("dismiss_stale_reviews")
        and reviews.get("require_last_push_approval")  # nobody approves what they pushed to another's
        and (rule.get("enforce_admins") or {}).get("enabled")
        and STATUS in checks.get("contexts", [])
        and not (rule.get("allow_force_pushes") or {}).get("enabled")
    ):
        raise Stopped(
            "Gitea remains authoritative. Protect main, including administrators, require an independent "
            f"review of the latest commit by somebody who did not push it, and {STATUS}, then repeat the command"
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
    if not fetch(old):
        raise Stopped(
            "No current settings main branch to compare; the settings repository is unchanged"
        )
    back = Gitea()
    git("fetch", "-q", back.remote, "refs/heads/main", host=back)
    if tree("FETCH_HEAD") != tree(MAIN):
        raise Stopped(
            "Reconcile the settings in Gitea by reviewed pull request first. No history was overwritten"
        )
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
        return
    token, there = stored("gitea-token-proposer"), store.get("settings/propose") or {}
    if (there.get("kind"), there.get("token")) != ("gitea", token):
        api = "https://gitea.netops.internal/api/v1"
        store.put("settings/propose", api=api, repository=REPOSITORY, kind="gitea", token=token)


def main(arguments):
    import getpass

    match arguments:
        case ["sync"]:
            _watched(lambda text: print(text, flush=True))
        case ["github", "off"]:
            disconnect()
            print(f"The settings live in {REPOSITORY} in Gitea again.")
        case ["github", "status"]:
            host = home()
            print(f"{host.name}: {host.repository}. Open proposals: {len(host.pulls())}")
        case ["github", url]:
            from .migration import approved

            approved("github", _enterprise(url).geturl())  # before asking for a token
            print(
                "A fine-grained token for this one repository, with read and write for Contents, Pull requests and "
                "Commit statuses:"
            )
            try:
                host = connect(url, getpass.getpass("Token: ").strip())
            except requests.RequestException as problem:
                raise Stopped(f"GitHub does not answer: {type(problem).__name__}") from None
            print(
                f"The settings live in {host.repository} now. Keep main protected (docs/settings.md)."
            )
