"""The settings repository: real Git repositories in a temporary folder, a stand-in for the web part of Gitea or GitHub."""

import base64
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netops import Refused, branches
from tools import gitea
from tools.setup import install, services, steps, yours
from tools.setup.services import Stopped, Waiting


def git(folder, *args, **kwargs):
    who = ("-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "core.autocrlf=false")
    done = subprocess.run(
        ["git", "-C", str(folder), *who, *args], capture_output=True, text=True, **kwargs
    )
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout.strip()


class UpgradeSource(unittest.TestCase):
    url = "https://release.example.org/network/release.git"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.object(services, "ROOT", self.root))
        self.enterContext(patch.object(services, "LOG", self.root / ".git" / "log"))
        self.enterContext(
            patch.dict(
                os.environ, RELEASE_URL=self.url, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"
            )
        )
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "Work release")
        git(self.root, "remote", "add", "origin", self.url)
        git(self.root, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.root, "branch", "-u", "origin/main")

    def test_environment_cannot_bypass_failed_upgrade_backup(self):
        (self.root / "initialized").touch()
        with (
            patch.dict(os.environ, NETOPS_NO_BACKUP="1"),
            patch.object(install, "ROOT", self.root),
            patch.object(install, "FOUNDATION", self.root),
            patch.object(install, "INSTALLED", self.root / "installed"),
            patch.object(install, "PREVIOUS", self.root / "previous"),
            patch.object(install, "UPGRADE", self.root / "upgrade.json"),
            patch.object(install, "git", return_value="a" * 40),
            patch.object(install, "backup", side_effect=Stopped("no space")),
            self.assertRaisesRegex(Stopped, "recovery backup failed"),
        ):
            install.safeguard()
        self.assertFalse((self.root / "previous").exists())

    def test_wrong_endpoint_or_git_rewrite_stops_before_fetch(self):
        for url in (
            "",
            "file:///tmp/work.git",
            "https://name:synthetic-url-canary@work.example/a/b",
            "https://GitHub.com.:443/a/b",
            "ssh://git@github.com/a/b",
            "http://git.example.org/a/b",
        ):
            with self.subTest(url), patch.dict(os.environ, RELEASE_URL=url):
                git(self.root, "remote", "set-url", "origin", url or self.url)
                with self.assertRaisesRegex(Stopped, "RELEASE_URL") as error:
                    install.fetch()
                self.assertNotIn("synthetic-url-canary", str(error.exception))
        git(self.root, "remote", "set-url", "origin", self.url)
        for key in (
            "remote.origin.pushurl",
            "remote.origin.url",
            "url.https://other.invalid/.insteadOf",
        ):
            with self.subTest(key):
                git(
                    self.root,
                    "config",
                    "--add",
                    key,
                    self.url if key.endswith("insteadOf") else "https://other.invalid/a/b",
                )
                with self.assertRaisesRegex(Stopped, "Only origin"):
                    install.fetch()
                if key == "remote.origin.url":
                    git(self.root, "config", "--replace-all", key, self.url)
                else:
                    git(self.root, "config", "--unset", key)

    def test_no_fallback_to_another_remote_or_branch(self):
        git(self.root, "remote", "add", "other", self.url)
        with self.assertRaisesRegex(Stopped, "Only origin"):
            install.fetch()
        git(self.root, "remote", "remove", "other")
        git(self.root, "branch", "--unset-upstream")
        with self.assertRaisesRegex(Stopped, "tracking"):
            install.fetch()
        git(self.root, "config", "branch.main.remote", "origin")
        git(self.root, "config", "branch.main.merge", "refs/heads/unreviewed")
        with self.assertRaisesRegex(Stopped, "tracking"):
            install.fetch()
        git(self.root, "switch", "-q", "--detach")
        with self.assertRaisesRegex(Stopped, "tracking"):
            install.fetch()
        git(self.root, "remote", "rename", "origin", "other")
        with self.assertRaisesRegex(Stopped, "Only origin"):
            install.fetch()
        git(self.root, "remote", "remove", "other")
        with self.assertRaisesRegex(Stopped, "Only origin"):
            install.fetch()

    def test_uncommitted_work_survives_on_an_approved_checkout(self):
        path = self.root / "edit"
        path.write_text("keep")
        with self.assertRaisesRegex(Stopped, "not committed"):
            install.fetch()
        self.assertEqual(path.read_text(), "keep")


class Host(yours.Gitea):
    """Where the settings live, without its web API."""

    def __init__(self, folder):
        self.remote, self.login, self.repository = str(folder), "", "network/settings"
        self.open, self.told, self.reviewed, self.number = {}, [], True, 0

    def call(self, method, path):
        """The commits of a pull request."""
        found = git(
            self.remote, "log", "-z", "--format=%B", f"main..{self.open[int(path.split('/')[2])]}"
        )
        return [{"commit": {"message": text}} for text in found.split("\0")]

    def pulls(self):
        return [(n, branch, git(self.remote, "rev-parse", branch)) for n, branch in self.open.items()]

    def propose(self, branch, commit, title):
        self.number += 1
        self.open[self.number] = branch
        return self.number

    def tell(self, commit, state, text):
        self.told.append((state, text))

    def approved(self, number):
        if number not in self.open:
            return None
        return git(self.remote, "rev-parse", self.open[number]) if self.reviewed else ""

    def merge(self, number, head):
        git(self.remote, "update-ref", "refs/heads/main", head)
        del self.open[number]


class Elsewhere(yours.Gitea):
    """The code or the flows, where people propose changes too: {number: (branch, commit)}."""

    def __init__(self, repository):
        self.repository, self.open, self.reviewed, self.merged = repository, {}, set(), []

    def pulls(self):
        return [(number, *about) for number, about in self.open.items()]

    def approved(self, number):
        return self.open[number][1] if number in self.reviewed else ""

    def merge(self, number, head):
        self.merged.append(head)
        del self.open[number]


class Settings(unittest.TestCase):
    CODE = {
        "tools/a.py": "code\n",
        "standards/contexts/global.yml": "ntp: shipped\n",
        "standards/ports/edge.j2": "edge\n",
        "inventory/cameras.yml": "{}\n",
    }

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.code, self.own = self.root / "blueprint.git", self.root / "settings.git"
        for bare in (self.code, self.own):
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        self.commit(self.code, self.CODE, "the code")
        self.host, self.state, self.blueprint_approved = Host(self.own), "success", True
        self.person = "jdoe"  # who is signed in on the server
        self.elsewhere = {name: Elsewhere(name) for name in (services.BLUEPRINT, yours.FLOWS)}
        for target, name, value in (
            (yours, "Gitea", self.elsewhere.__getitem__),
            (yours, "LOCAL", self.root / "local.git"),
            (yours, "NOTES", self.root / "notes.json"),
            (yours, "home", lambda: self.host),
            (services.Settings, "path", self.root / "compose.env"),  # never this computer's
            (services, "GITEA_REPO", str(self.code)),
            (services, "stored", lambda name: ""),
            (yours, "stored", lambda name: ""),
            (services, "_who", lambda: f"By somebody\n\nStarted by: {self.person}"),
            (services, "ask_proposer", lambda: self.person),
            (services, "check_state", lambda commit, event="pull_request": self.state),
            (services, "checked", lambda branch, *rest: branch),
            (services, "finish", self.finish),
        ):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)

    def finish(self, branch, *rest):
        if not self.blueprint_approved:
            raise Waiting(f"{branch} still needs an approval")
        git(self.code, "update-ref", "refs/heads/main", branch)

    def approvals(self, given):
        """Whether somebody else approves proposals where the settings live."""
        self.host.reviewed = given

    def person_merges(self, number):
        git(self.own, "update-ref", "refs/heads/main", self.host.open.pop(number))

    def commit(self, bare, files, message, branch="main", remove=()):
        """A commit on top of main of a bare repository, as a person's push makes it."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            git(self.root, "clone", "-q", str(bare), work)
            git(work, "checkout", "-q", "-B", branch)
            for name, text in files.items():
                path = Path(work, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8", newline="\n")
            for name in remove:
                Path(work, name).unlink()
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", message)
            git(work, "push", "-q", "--force", "origin", f"HEAD:refs/heads/{branch}")
            return git(work, "rev-parse", "HEAD")

    def file(self, name, bare=None):
        return git(bare or self.code, "show", f"main:{name}")

    def start(self):
        self.assertTrue(yours.start({"standards/contexts/global.yml": "ntp: mine\n"}))
        yours.sync()

    def test_settings_go_on_top_of_the_code(self):
        self.start()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: mine")
        self.assertEqual(self.file("tools/a.py"), "code")
        self.assertIn("Change them by pull request", self.file("README.md", self.own))
        with self.assertRaises(AssertionError):
            self.file("README.md")
        before = git(self.code, "rev-parse", "main")
        yours.sync()
        self.assertEqual(git(self.code, "rev-parse", "main"), before, "nothing new, nothing done")
        self.assertFalse(
            yours.start({"inventory/x.yml": "never\n"}), "only an empty repository is filled"
        )

    def test_two_that_push_the_same_commit_at_once_both_succeed(self):
        commit = git(self.code, "rev-parse", "main")
        real = yours.git

        def refused(*args, **more):
            if args[0] == "push":
                raise Stopped("cannot lock ref")
            return real(*args, **more)

        with patch.object(yours, "git", refused):
            with self.assertRaisesRegex(Stopped, "cannot lock ref"):
                yours.to_code(commit, "settings/main")
            git(self.code, "update-ref", "refs/heads/settings/main", commit)
            yours.to_code(commit, "settings/main")

    def test_a_new_version_of_the_code_never_replaces_them(self):
        self.start()
        self.commit(
            self.code,
            {"standards/contexts/global.yml": "ntp: shipped 2\n", "tools/a.py": "new\n"},
            "v2",
        )
        yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: mine")
        self.assertEqual(self.file("tools/a.py"), "new")

    def test_a_file_taken_back_is_the_shipped_one_again_and_an_own_one_goes(self):
        self.start()
        self.commit(self.own, {"inventory/own.yml": "a\n"}, "one more")
        yours.sync()
        self.assertEqual(self.file("inventory/own.yml"), "a")
        self.commit(self.own, {}, "back", remove=["inventory/own.yml", "standards/contexts/global.yml"])
        yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: shipped")
        with self.assertRaises(AssertionError):
            self.file("inventory/own.yml")

    def test_a_proposal_says_who_started_it_and_waits_for_somebody_else(self):
        """On GitHub people merge, so there its required check waits for that approval."""
        self.start()
        self.approvals(False)
        files = {"standards/configlets/ios/new.j2": "x\n"}
        self.commit(self.own, files, "Standard: new\n\nStarted by: colleague", branch="new")
        self.host.open[1] = "new"
        yours.sync()  # its checks start
        yours.sync()
        github = self.host.kind == "github"
        state, text = self.host.told[-1]
        self.assertEqual(state, "pending" if github else "success")
        self.assertIn("colleague started this: somebody else approves it", text)
        if github:
            self.github.reviewer = "colleague"
            yours.sync()
            self.assertEqual(self.host.told[-1][0], "pending")
            self.github.reviewer = "somebody"
            yours.sync()
            self.assertEqual(self.host.told[-1][0], "success")

    def test_code_cannot_come_in_as_a_setting(self):
        self.start()
        self.commit(self.own, {"automation/catalog.yml": "jobs: {}\n"}, "sneaky", branch="evil")
        self.host.open[7] = "evil"
        yours.sync()
        self.assertEqual(
            self.host.told,
            [("failure", "Not a setting, so it may not be here: automation/catalog.yml")],
        )
        with self.assertRaisesRegex(Stopped, "Not a setting"):
            yours.publish({"tools/setup/install.py": "x"}, "no")

    def test_a_proposal_gets_the_result_of_the_checks(self):
        self.start()
        self.approvals(False)
        self.commit(self.own, {"standards/contexts/global.yml": "ntp: next\n"}, "next", branch="ntp")
        self.host.open[1] = "ntp"
        self.state = "pending"
        yours.sync()
        yours.sync()
        self.assertEqual([state for state, _ in self.host.told], ["pending"], "told once")
        self.assertEqual(
            git(self.code, "show", "settings/ntp:standards/contexts/global.yml"), "ntp: next"
        )
        self.assertEqual(
            self.file("standards/contexts/global.yml"), "ntp: mine", "not merged, not live"
        )
        self.state = "failure"
        yours.sync()
        self.assertIn("branch settings/ntp", self.host.told[-1][1])
        self.commit(
            self.own, {"standards/contexts/global.yml": "ntp: better\n"}, "better", branch="ntp"
        )
        self.state = "success"
        yours.sync()
        yours.sync()
        self.assertEqual(
            [state for state, _ in self.host.told], ["pending", "failure", "pending", "success"]
        )
        self.person_merges(1)
        yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: better")
        self.assertNotIn("settings/ntp", git(self.code, "branch", "--list"), "its branch is gone")

    def test_what_somebody_else_approved_is_merged_by_the_platform(self):
        """In Gitea nobody else can merge. On GitHub people do, by the rules set there."""
        self.start()
        self.approvals(True)
        self.commit(self.own, {"standards/contexts/global.yml": "ntp: next\n"}, "next", branch="ntp")
        self.host.open[1] = "ntp"
        self.state = "pending"
        yours.sync()
        yours.sync()
        self.assertIn(1, self.host.open, "approved, but its checks have not passed")
        self.state = "success"
        self.approvals(False)
        yours.sync()
        self.assertIn(1, self.host.open, "checked, but nobody approved it")
        self.approvals(True)
        with patch.object(self.host, "merge", side_effect=Stopped("answered 405: conflict")):
            yours.sync()  # the pull request shows it; the rest goes on
        yours.sync()
        yours.sync()
        merged = self.host.kind == "gitea"
        self.assertEqual(1 not in self.host.open, merged)
        self.assertEqual(
            self.file("standards/contexts/global.yml"), "ntp: next" if merged else "ntp: mine"
        )

    def test_what_people_change_in_the_code_or_the_flows_is_merged_too(self):
        self.start()
        code, flows = self.elsewhere[services.BLUEPRINT], self.elsewhere[yours.FLOWS]
        code.open = {1: ("job", "a"), 2: ("version-1", "b"), 3: ("settings/main", "c"), 4: ("no", "d")}
        code.reviewed = {1, 2, 3}
        flows.open, flows.reviewed = {5: ("undo", "e"), 6: ("draw", "f")}, {5}
        self.state = "failure"
        yours.sync()
        self.assertEqual((code.merged, flows.merged), ([], ["e"]), "flows have no check")
        self.state = "success"
        yours.sync()
        yours.sync()
        self.assertEqual(
            code.merged, ["a"], "a version and settings/main belong to the run that made them"
        )
        self.assertEqual(sorted([*code.open, *flows.open]), [2, 3, 4, 6])

    def test_review_sees_a_successful_rerun_of_the_same_commit(self):
        self.start()
        self.approvals(False)
        self.commit(self.own, {"standards/contexts/global.yml": "ntp: next\n"}, "next", branch="ntp")
        self.host.open[1] = "ntp"
        self.state = "failure"
        yours.sync()
        yours.sync()
        yours.sync()
        self.state = "success"
        yours.sync()
        self.assertEqual([s for s, _ in self.host.told], ["pending", "failure", "success"])
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: mine")

    def test_sync_waits_for_nobody_and_keeps_what_is_to_be_approved(self):
        self.start()
        self.approvals(False)
        self.blueprint_approved = False
        with patch.dict(os.environ, GIT_COMMITTER_DATE="2040-01-01T00:00:00+00:00"):
            self.commit(self.own, {"standards/contexts/global.yml": "ntp: next\n"}, "next")
        self.commit(self.own, {"standards/contexts/global.yml": "ntp: other\n"}, "other", branch="ntp")
        self.host.open[1] = "ntp"
        yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: mine", "not approved")
        self.assertEqual([state for state, _ in self.host.told], ["pending"], "others go on")
        head = git(self.code, "rev-parse", "settings/main")
        # Dated by what it is made of, not by the run: a later run makes the same commit, so its approval stays.
        self.assertTrue(git(self.code, "log", "-1", "--format=%cI", head).startswith("2040-01-01"))
        yours.sync()
        self.assertEqual(git(self.code, "rev-parse", "settings/main"), head)
        self.blueprint_approved = True
        yours.sync()
        self.assertEqual(git(self.code, "rev-parse", "main"), head)

    def test_sync_does_not_wait_for_checks_either(self):
        self.start()
        self.commit(self.own, {"standards/contexts/global.yml": "ntp: next\n"}, "next")

        def checked(branch, commit, title, say, timeout):
            services.wait_for_checks("c" * 40, branch, timeout=timeout)
            return branch

        self.state = "pending"
        # Not time.sleep itself: waiting for a slow git uses that too. The first call ends it, or it would try for minutes.
        clock = SimpleNamespace(
            monotonic=time.monotonic, sleep=Mock(side_effect=AssertionError("it waits"))
        )
        with patch.object(services, "checked", checked), patch.object(services, "time", clock):
            yours.sync()
            self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: mine")
            self.state = "success"
            yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: next")

    def test_publish_goes_on_with_its_proposal_once_somebody_approved(self):
        self.start()
        files = {"inventory/onboarding.yml": "management_networks: [192.0.2.0/24]\n"}
        self.approvals(False)
        with self.assertRaisesRegex(Waiting, "other than its author"):
            yours.publish(files, "Networks", timeout=0)
        first = dict(self.host.open)
        with self.assertRaises(Waiting):
            yours.publish(files, "Networks", timeout=0)
        self.assertEqual(self.host.open, first, "no second proposal; the first one keeps its approval")
        with self.assertRaises(AssertionError):
            self.file("inventory/onboarding.yml", self.own)
        self.approvals(True)
        self.blueprint_approved = False  # the settings are merged, the platform's side is not approved
        with self.assertRaises(Waiting):
            yours.publish(files, "Networks", timeout=0)
        with self.assertRaises(Waiting):
            yours.publish(files, "Networks", timeout=0)
        with self.assertRaises(AssertionError):
            self.file("inventory/onboarding.yml")
        self.blueprint_approved = True
        self.assertFalse(yours.publish(files, "Networks", timeout=0))
        self.assertEqual(self.file("inventory/onboarding.yml"), "management_networks: [192.0.2.0/24]")

    def test_the_newest_change_counts_also_one_made_in_the_browser(self):
        self.start()
        before = git(self.own, "rev-parse", "main")

        def merged(text, *said):
            """A proposal as the platform merges it: its own commit, and the merge."""
            own = self.commit(
                self.own, {"inventory/onboarding.yml": f"a: {text}\n"}, *said[:1], branch="new"
            )
            old, tree = (git(self.own, "rev-parse", name) for name in ("main", f"{own}^{{tree}}"))
            message = "\n\n".join(["Merge pull request", *said[1:]])
            made = git(self.own, "commit-tree", tree, "-p", old, "-p", own, "-m", message)
            git(self.own, "update-ref", "refs/heads/main", made)
            yours.fetch(self.host)
            return yours._starter(before, made)

        self.assertEqual(
            merged(1, "Networks\n\nStarted by: bob", "Started by: bob"), "Started by: bob\n\n"
        )
        self.assertEqual(merged(2, "in the browser", "Started by: anna"), "Started by: anna\n\n")
        self.assertEqual(
            merged(3, "Networks\n\nStarted by: bob"), "Started by: bob\n\n", "a person merged it"
        )
        self.assertEqual(merged(4, "in the browser"), "", "nor is bob's older one taken for it")

    def test_half_a_note_is_none(self):
        """A full disk leaves an empty file: the timer goes on as soon as there is room."""
        self.start()
        yours.NOTES.write_text("")
        yours.sync()
        self.assertEqual(yours.noted(yours.NOTES), {})
        self.assertEqual(yours.noted(yours.NOTES.with_name("none")), {})
        self.assertEqual(yours.NOTES.read_text(), "{}\n")

    def test_whoever_starts_a_setting_is_named_on_both_proposals(self):
        self.start()
        self.approvals(False)
        with self.assertRaises(Waiting):
            yours.publish({"inventory/onboarding.yml": "a: 1\n"}, "Networks", timeout=0)
        ((number, _, _),) = self.host.pulls()
        self.assertEqual(services.starters(self.host.call, number), ["jdoe"])
        state, text = self.host.told[-1]
        self.assertEqual(state, "pending" if self.host.kind == "github" else "success")
        self.assertIn("jdoe started this: somebody else approves it", text)
        # A colleague goes on with it: it stays the proposal of the one who started it.
        self.person = "ann"
        self.approvals(True)
        self.blueprint_approved = False
        with self.assertRaises(Waiting):
            yours.publish({"inventory/onboarding.yml": "a: 1\n"}, "Networks", timeout=0)

        def names():
            said = git(self.code, "log", "-1", "--format=%B", "settings/main")
            return services.STARTED.findall(said), said.splitlines()[-1].split(":")[0]

        self.assertEqual(names(), (["jdoe"], "Settings"))
        # Of two people one always is left to approve: the newest change decides.
        with self.assertRaises(Waiting):
            yours.publish({"inventory/schedules.yml": "schedules: []\n"}, "Jobs", timeout=0)
        self.assertEqual(names()[0], ["ann"])
        self.blueprint_approved = True
        yours.sync()
        self.assertEqual(self.file("inventory/schedules.yml"), "schedules: []")

    def test_an_offer_is_made_once_and_waits_for_nobody(self):
        self.start()
        self.approvals(False)
        files = {"inventory/schedules.yml": "schedules: [discover]\n"}
        number = yours.offer(files, "Recurring jobs")
        self.assertIsNone(yours.offer(files, "Recurring jobs"), "it is open already")
        self.assertEqual([row[0] for row in self.host.pulls()], [number])
        yours.sync()  # its checks start
        yours.sync()
        self.assertEqual(yours.setting("inventory/schedules.yml"), "", "nobody approved it")
        self.approvals(True)
        yours.sync()
        if self.host.kind == "github":
            self.person_merges(number)
        yours.sync()
        self.assertEqual(self.file("inventory/schedules.yml"), "schedules: [discover]")
        self.assertIsNone(yours.offer(files, "Recurring jobs"))

    def test_sync_keeps_netdisco_in_step_and_retries_a_failed_restart(self):
        self.start()
        scope = "inventory/onboarding.yml"
        self.commit(self.own, {scope: "management_networks: [192.0.2.0/24]\n"}, "networks")
        yours.sync()
        here, env = self.root / "here", self.root / "compose.env"
        git(self.root, "clone", "-q", str(self.code), str(here))
        env.write_text(
            'COMPOSE_PROFILES=netdisco\nNETDISCO_WITH_CONFIGURATION={"discover_only":["198.51.100.0/24"]}\n'
        )

        def polled():
            raw = services.settings.get("NETDISCO_WITH_CONFIGURATION")
            return json.loads(raw)["discover_only"]

        with (
            patch.object(services, "ROOT", here),
            patch.object(services, "compose", side_effect=[Stopped("no docker"), "", ""]) as compose,
            patch.object(install, "_installed", return_value=False) as installed,
        ):
            # A newer version waits in the folder: its database would start, away from the services that run.
            yours.sync()
            compose.assert_not_called()
            installed.return_value = True
            with self.assertRaisesRegex(Stopped, "no docker"):
                yours.sync()
            yours.sync()
            yours.sync()
            self.assertEqual((compose.call_count, polled()), (2, ["192.0.2.0/24"]))
            # Narrowed by the onboarding and not published yet: the merged, wider list does not come back.
            (here / scope).write_text("management_networks: [192.0.2.0/28]\n")
            services.polling_scope(["192.0.2.0/28"])
            yours.sync()
            self.assertEqual((compose.call_count, polled()), (3, ["192.0.2.0/28"]))

    def test_publish_is_a_checked_proposal_and_live_at_once(self):
        self.start()
        said = []
        self.assertTrue(yours.publish({"inventory/onboarding.yml": "a: 1\n"}, "Networks", said.append))
        self.assertEqual(self.file("inventory/onboarding.yml"), "a: 1")
        self.assertEqual(self.file("inventory/onboarding.yml", self.own), "a: 1")
        self.assertIn("By somebody", git(self.own, "log", "-1", "--format=%B", "main"))
        self.assertFalse(yours.publish({"inventory/onboarding.yml": "a: 1\n"}, "Networks"))
        before = git(self.code, "rev-parse", "main")
        yours.sync()
        self.assertEqual(git(self.code, "rev-parse", "main"), before)


class Github:
    """The part of GitHub's REST interface that is used (docs.github.com/rest, 2022-11-28), for a bare repository."""

    def __init__(self, folder):
        self.folder, self.pulls, self.statuses = str(folder), {}, []
        self.reviewer = "colleague"  # approves whatever a pull request holds; None: nobody does
        world = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self, code, value):
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

            def do_GET(self):
                self.handle_one("GET")

            def do_POST(self):
                self.handle_one("POST")

            def do_PUT(self):
                self.handle_one("PUT")

            def handle_one(self, method):
                if self.headers["Authorization"] != "Bearer gh-token":
                    return self.answer(401, {"message": "Bad credentials"})
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
                path = self.path.removeprefix("/repos/acme/netops-settings").split("?")[0]
                return self.answer(*world.call(method, path, body))

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.api = f"http://127.0.0.1:{self.server.server_port}"

    def git(self, *args, **kwargs):
        return git(self.folder, *args, **kwargs)

    def call(self, method, path, body):
        if (method, path) == ("GET", ""):
            return 200, {"private": True, "permissions": {"push": True}}
        if (method, path) == ("GET", "/pulls"):
            return 200, [
                {
                    "number": n,
                    "head": {"ref": b, "sha": self.git("rev-parse", b)},
                    "base": {"ref": "main"},
                }
                for n, b in self.pulls.items()
            ]
        if (method, path) == ("POST", "/pulls"):
            number = len(self.pulls) + 1
            self.pulls[number] = body["head"]
            return 201, {
                "number": number,
                "head": {"sha": self.git("rev-parse", body["head"])},
                "html_url": f"https://git.example.org/acme/netops-settings/pull/{number}",
            }
        if method == "GET" and path.startswith("/pulls/"):
            number = int(path.split("/")[2])
            merged = number not in self.pulls
            head = "" if merged else self.git("rev-parse", self.pulls[number])
            if path.endswith("/commits"):
                found = self.git("log", "-z", "--format=%B", f"main..{head}").split("\0")
                return 200, [{"commit": {"message": text}} for text in found]
            if not path.endswith("/reviews"):
                return 200, {
                    "state": "closed" if merged else "open",
                    "merged": merged,
                    "head": {"sha": head},
                    "base": {"ref": "main"},
                    "user": {"login": "setup"},
                }
            review = {"state": "APPROVED", "commit_id": head, "user": {"login": self.reviewer}}
            return 200, [review] if self.reviewer else []
        if method == "GET" and path.startswith("/collaborators/"):
            return 200, {"permission": "write"}
        if method == "PUT" and path.startswith("/pulls/"):
            number = int(path.split("/")[2])
            head = self.git("rev-parse", self.pulls[number])
            if ("success", head) not in self.statuses:
                return 405, {"message": "Required status check is expected"}
            if body["sha"] != head:
                return 409, {"message": "Head branch was modified"}
            self.git("update-ref", "refs/heads/main", head)
            del self.pulls[number]
            return 200, {"merged": True}
        if method == "POST" and path.startswith("/statuses/"):
            self.statuses.append((body["state"], path.split("/")[2]))
            return 201, {}
        if (method, path) == ("GET", "/git/ref/heads/main"):
            return 200, {"object": {"sha": self.git("rev-parse", "main")}}
        if (method, path) == ("POST", "/git/refs"):
            if self.git("for-each-ref", body["ref"]):
                return 422, {"message": "Reference already exists"}
            self.git("update-ref", body["ref"], body["sha"])
            return 201, {}
        name = path.removeprefix("/contents/")
        there = self.git("ls-tree", "main", "--", name).split()
        if method == "GET":
            return (200, {"sha": there[2]}) if there else (404, {"message": "Not Found"})
        if (there[2] if there else None) != body.get("sha"):
            return 409, {"message": "sha does not match"}
        item = self.git(
            "hash-object", "-w", "--stdin", input=base64.b64decode(body["content"]).decode()
        )
        index = os.environ | {"GIT_INDEX_FILE": str(Path(self.folder, "test-index"))}
        self.git("read-tree", body["branch"], env=index)
        self.git("update-index", "--add", "--cacheinfo", f"100644,{item},{name}", env=index)
        made = self.git("write-tree", env=index)
        commit = self.git("commit-tree", made, "-p", body["branch"], "-m", body["message"])
        self.git("update-ref", f"refs/heads/{body['branch']}", commit)
        return 200, {"commit": {"sha": commit}}


class OnGitHub(Settings):
    """Everything above once more, with the settings on GitHub."""

    def setUp(self):
        super().setUp()
        self.github = Github(self.own)
        self.addCleanup(self.github.server.server_close)
        self.addCleanup(self.github.server.shutdown)
        self.host = yours.GitHub("https://git.example.org/acme/netops-settings", "gh-token")
        self.host.remote = str(self.own)
        self.host.http = services.Http(self.github.api, "Bearer gh-token", "GitHub")
        self.host.usable()
        self.host.open, self.host.told, tell = self.github.pulls, [], self.host.tell

        def told(commit, state, text):
            self.host.told.append((state, text))
            tell(commit, state, text)

        self.host.tell = told

    def approvals(self, given):
        self.github.reviewer = "colleague" if given else None

    def test_a_form_in_netbox_proposes_there(self):
        self.start()
        login = {
            "SETTINGS_API": self.github.api,
            "SETTINGS_REPOSITORY": "acme/netops-settings",
            "SETTINGS_KIND": "github",
            "SETTINGS_TOKEN": "gh-token",
        }
        files = {
            "standards/contexts/global.yml": "ntp: form\n",
            "standards/configlets/ios/new.j2": "x\n",
        }
        with (
            patch.dict(os.environ, login),
            patch.object(branches, "endpoint", lambda key: os.environ[key]),
        ):
            number, link = branches.propose(files, "template-ios-new", "Standard: new on ios", "why")
            with self.assertRaisesRegex(Refused, "already is a proposal"):
                branches.propose(files, "template-ios-new", "again", "")
        self.assertEqual((number, link), (1, "https://git.example.org/acme/netops-settings/pull/1"))
        self.state = "pending"
        yours.sync()
        self.state = "success"
        yours.sync()
        self.person_merges(1)
        yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: form")
        self.assertEqual(self.file("standards/configlets/ios/new.j2"), "x")


class GitHub(unittest.TestCase):
    def test_only_a_private_repository_the_token_may_write_to(self):
        host = yours.GitHub("https://git.example.org/acme/netops-settings.git", "t")
        self.assertEqual(
            (host.api, host.repository), ("https://git.example.org/api/v3", "acme/netops-settings")
        )
        for answer, why in (
            (None, "wrong name, or no access"),
            ({"private": False}, "is public"),
            ({"private": True, "permissions": {"push": False}}, "may only read"),
        ):
            with (
                self.subTest(why),
                patch.object(host, "call", return_value=answer),
                self.assertRaisesRegex(Stopped, why),
            ):
                host.usable()
        for wrong in (
            "http://git.example.org/a/b",
            "https://git.example.org/a",
            "git@github.com:a/b.git",
            "https://github.com/a/b",
            "https://API.GitHub.com.:443/a/b",
            "https://git.example.org@github.com/a/b",
            "https://token@git.example.org/a/b",
            "https://git.example.org/a/b?secret=x",
        ):
            with self.subTest(wrong), self.assertRaisesRegex(Stopped, "address like"):
                yours.GitHub(wrong, "t")

    def test_only_the_present_approval_of_another_writer_counts(self):
        host = yours.GitHub("https://git.example.org/acme/netops-settings", "t")

        def review(login="colleague", state="APPROVED", commit="head"):
            return {"state": state, "commit_id": commit, "user": {"login": login}}

        for why, reviews, expected in (
            ("approved", [review(), review(state="COMMENTED")], "head"),
            ("by the author", [review("setup")], ""),
            ("of an older commit", [review(commit="old")], ""),
            ("dismissed", [review(), review(state="DISMISSED")], ""),
            ("changes wanted", [review(), review("other", "CHANGES_REQUESTED")], ""),
            ("by a reader", [review("reader")], ""),
        ):

            def call(method, path, reviews=reviews):
                if path.startswith("/collaborators/"):
                    return {"permission": "read" if "reader" in path else "write"}
                if "/reviews" in path:
                    return reviews
                if "/commits" in path:
                    return []
                return {
                    "state": "open",
                    "head": {"sha": "head"},
                    "base": {"ref": "main"},
                    "user": {"login": "setup"},
                }

            with self.subTest(why), patch.object(host, "call", call):
                self.assertEqual(host.approved(1), expected)

    def test_public_github_refused_before_requesting_or_using_a_login(self):
        with self.assertRaisesRegex(Stopped, "Enterprise"):
            yours.main(["github", "https://github.com/acme/settings"])
        with (
            patch.dict(os.environ, SETTINGS_API="https://api.github.com"),
            self.assertRaisesRegex(Refused, "public GitHub"),
        ):
            branches.propose({"inventory/example": "private"}, "change", "title", "body")


class Blueprint:
    """Gitea's answers about one pull request of network/blueprint, authored by the setup account."""

    def __init__(self, *reviews):
        self.reviews, self.merges, self.refusal = list(reviews), [], ""
        self.messages = ["Settings"]
        self.pull = {
            "id": 70,
            "state": "open",
            "head": {"sha": "head"},
            "base": {"ref": "main"},
            "user": {"login": "bootstrap"},
        }

    @staticmethod
    def review(**changes):
        return {
            "state": "APPROVED",
            "official": True,
            "stale": False,
            "dismissed": False,
            "commit_id": "head",
            "user": {"login": "colleague"},
            "submitted_at": "2026-01-01T12:00:00+01:00",
        } | changes

    def call(self, method, path, body=None, missing=False):
        path = path.removeprefix("/repos/network/blueprint/pulls/7")
        if method == "POST":
            if self.refusal:
                raise Stopped(self.refusal)
            self.merges.append(body)
            return None
        if path.startswith(("/reviews", "/commits")):
            page = int(path.rsplit("page=", 1)[1])
            commits = [{"commit": {"message": text}} for text in self.messages]
            rows = self.reviews if path.startswith("/reviews") else commits
            return rows[(page - 1) * 50 : page * 50]
        return self.pull


class Proposer(unittest.TestCase):
    """Gitea sees the installer's account behind every proposal made on the server; the person has to say who that is."""

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        people = {
            name.lower(): {"login": name} for name in ("JDoe", "ann", "bootstrap", "netops-flows")
        }
        server = SimpleNamespace(
            call=lambda method, path, missing: people.get(path.removeprefix("/users/").lower())
        )
        self.terminal = self.enterContext(patch.object(services, "terminal"))
        for target, name, value in (
            (services, "PROPOSERS", Path(folder, "proposers.json")),
            (services, "gitea", lambda: server),
            (services.os, "uname", lambda: SimpleNamespace(nodename="netops")),
        ):
            self.enterContext(patch.object(target, name, value, create=True))
        self.enterContext(patch.dict(os.environ, SUDO_USER="operator"))
        self.enterContext(patch.object(services, "_answered", ""))

    def test_only_an_account_of_a_person_is_taken(self):
        for name in ("", " ", "nobody", "bootstrap", "Bootstrap", "netops-flows"):
            with self.subTest(name), self.assertRaisesRegex(Stopped, "own account in Gitea"):
                services.set_proposer(name)
        self.assertEqual(services.proposer(), "")
        with self.assertRaisesRegex(Stopped, "Nothing was proposed"):
            services._who()
        self.assertEqual(services.set_proposer(" jdoe "), "JDoe")
        with patch.dict(os.environ, SUDO_USER="another"):
            self.assertEqual(services.proposer(), "", "somebody else who works on this server")
        self.assertEqual(services.proposer(), "JDoe")

    def test_the_terminal_asks_every_time_and_a_script_needs_an_earlier_answer(self):
        self.terminal.return_value = False
        with self.assertRaisesRegex(Stopped, "in a terminal once"):
            services.ask_proposer()
        self.terminal.return_value = True
        for given, expected in (("jdoe", "JDoe"), ("", "JDoe"), ("ann", "ann")):
            services._answered = ""  # another command
            with patch("builtins.input", return_value=given) as asked, patch("builtins.print"):
                self.assertEqual(services.ask_proposer(), expected)
                self.assertEqual(services.ask_proposer(), expected)
                asked.assert_called_once()
        self.terminal.return_value, services._answered = False, ""
        self.assertEqual(services.ask_proposer(), "ann")

    def test_before_anybody_is_listed_it_says_that_only_people_can_make_sure(self):
        self.terminal.return_value = True
        for people, said in (({}, 1), ({"ann": {"operator": "ann"}}, 0)):
            with (
                patch.object(services, "_people", return_value=people),
                patch("builtins.input", return_value="ann"),
                patch("builtins.print") as out,
            ):
                services._answered = ""
                services.ask_proposer()
                lines = " ".join(str(call) for call in out.call_args_list)
                self.assertEqual(lines.count("a second person has to approve"), said)
                self.assertEqual("a second person" in steps._account().help, bool(said))

    def test_whoever_runs_the_setup_cannot_approve_what_it_proposes(self):
        services.set_proposer("jdoe")
        for login, counts in (("jdoe", False), ("JDoe", False), ("ann", True)):
            server = Blueprint(Blueprint.review(user={"login": login}))
            server.messages = [f"Onboarding: networks\n\n{services._who()}"]

            def call(method, path, server=server):
                return server.call(method, "/repos/network/blueprint" + path)

            with self.subTest(login), patch.object(services, "sql", return_value=[]):
                self.assertEqual(services.gitea_approved(call, 7), "head" if counts else "")


class Approval(unittest.TestCase):
    def setUp(self):
        self.history = [["29", "bootstrap", "1767261600"]]  # 2026-01-01 10:00 UTC: it was opened
        self.asked = []
        change = patch.object(services, "sql", lambda *query: self.asked.append(query) or self.history)
        change.start()
        self.addCleanup(change.stop)

    def finish(self, server):
        with (
            patch.object(services, "gitea", lambda: server),
            patch.object(services, "follow") as follow,
        ):
            services.finish(7, timeout=0)
        follow.assert_called_once_with()

    def test_nothing_but_a_present_approval_of_somebody_else_merges(self):
        review = Blueprint.review
        for why, row in (
            ("none", None),
            ("by the author", review(user={"login": "bootstrap"})),
            ("stale", review(stale=True)),
            ("dismissed", review(dismissed=True)),
            ("of an older commit", review(commit_id="old")),
            ("without write access", review(official=False)),
            ("by a service account", review(user={"login": "netops-proposer"})),
            ("only a comment", review(state="COMMENT")),
        ):
            server = Blueprint(*([row] if row else []))
            with self.subTest(why), self.assertRaisesRegex(Waiting, "approval"):
                self.finish(server)
            self.assertEqual(server.merges, [])

    def test_the_second_account_of_the_author_is_no_second_person(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(services, "ROOT", Path(folder)):
            listed = Path(folder, "automation/access.yml")
            listed.parent.mkdir()
            listed.write_text(
                "people:\n"
                "  jdoe: {operator: jdoe, privileged: jdoe-adm@example.org}\n"
                "  ann: {operator: ann, privileged: ann-adm}\n"
                "viewers: []\nservices: {}\n",
                encoding="utf-8",
            )
            github = yours.GitHub("https://git.example.org/acme/netops-settings", "t")
            for author, login, counts in (
                ("jdoe", "jdoe-adm", False),
                ("JDoe-adm", "jdoe", False),
                ("jdoe", "jdoe", False),
                ("jdoe", "ann-adm", True),
                ("jdoe", "not-listed", True),
            ):
                server = Blueprint(Blueprint.review(user={"login": login}))
                server.pull["user"] = {"login": author}

                def call(method, path, server=server):
                    if path.startswith("/collaborators/"):
                        return {"permission": "write"}
                    return server.call(method, "/repos/network/blueprint" + path)

                with self.subTest(author=author, login=login):
                    self.assertEqual(services.gitea_approved(call, 7), "head" if counts else "")
                    with patch.object(github, "call", call):
                        self.assertEqual(github.approved(7), "head" if counts else "")
            # New template: an account of the platform proposes, for the person its commit names.
            for starter, login, counts in (
                ("jdoe", "jdoe", False),
                ("jdoe", "jdoe-adm", False),
                ("jdoe-adm@example.org", "JDoe", False),
                ("not-listed", "Not-Listed", False),
                ("not-listed@example.org", "not-listed", False),
                ("jdoe", "ann-adm", True),
            ):
                server = Blueprint(Blueprint.review(user={"login": login}))
                server.pull["user"] = {"login": "netops-proposer"}
                server.messages = [f"Standard: ntp\n\nStarted by: {starter}", *["More"] * 50]

                def call(method, path, server=server):
                    if path.startswith("/collaborators/"):
                        return {"permission": "write"}
                    return server.call(method, "/repos/network/blueprint" + path)

                with self.subTest(starter=starter, login=login):
                    self.assertEqual(services.gitea_approved(call, 7), "head" if counts else "")
                    with patch.object(github, "call", call):
                        self.assertEqual(github.approved(7), "head" if counts else "")
            # Without knowing who is who nothing is merged.
            listed.write_text("people: [", encoding="utf-8")
            with self.assertRaisesRegex(Stopped, "access.yml"):
                self.finish(Blueprint(Blueprint.review()))

    def test_an_approval_from_before_a_change_of_the_target_does_not_count(self):
        """Gitea keeps it, although against the other branch the reviewer did not see every change."""
        server = Blueprint(Blueprint.review())
        self.history.append(["25", "bootstrap", "1767265200"])  # 11:00 UTC, the same second
        with self.assertRaisesRegex(Waiting, "approval"):
            self.finish(server)
        server.reviews.append(Blueprint.review(submitted_at="2026-01-01T12:00:01+01:00"))
        server.pull["base"] = {"ref": "side"}
        with self.assertRaisesRegex(Stopped, "not into main"):
            self.finish(server)
        self.assertEqual(server.merges, [])
        server.pull["base"] = {"ref": "main"}
        self.finish(server)
        self.assertEqual([body["head_commit_id"] for body in server.merges], ["head"])

    def test_what_somebody_pushed_before_it_was_open_is_not_proposed(self):
        """Gitea would not know who that was, and so would take that person's own approval."""
        calls = []

        def call(method, path, body=None):
            calls.append((method, path, body))
            return {"number": 7, "head": {"sha": "theirs"}}

        self.assertEqual(services.new_pull(call, {"head": "version-main"}, "theirs")["number"], 7)
        with self.assertRaisesRegex(Stopped, "Somebody changed the branch version-main"):
            services.new_pull(call, {"head": "version-main"}, "ours")
        self.assertEqual(calls[-1], ("PATCH", "/pulls/7", {"state": "closed"}))
        # Opened again it still has that commit.
        server = Blueprint(Blueprint.review())
        self.history.append(["2", "colleague", "1767261660"])
        self.finish(server)
        self.history.append(["2", "bootstrap", "1767261661"])
        with self.assertRaisesRegex(Stopped, "open a new one"):
            self.finish(server)
        self.assertEqual(len(server.merges), 1)

    def test_whoever_pushed_to_it_approves_nothing_of_it(self):
        """Gitea takes an approval of everybody but the one who opened it, also for content that person never saw."""
        self.history.append(["29", "colleague", "1767261660"])
        self.history.append(["29", "", "1767261661"])  # an account that is gone
        server = Blueprint(Blueprint.review())
        with self.assertRaisesRegex(Waiting, "whoever pushed to it"):
            self.finish(server)
        self.assertEqual(server.merges, [])
        self.assertIn("p.id = 70 ", self.asked[0][1])
        server.reviews.append(Blueprint.review(user={"login": "third"}))
        self.finish(server)
        self.assertEqual(len(server.merges), 1)

    def test_the_check_is_the_run_of_that_commit_and_not_a_status_somebody_posted(self):
        def run(number, status="completed", conclusion="success", path="validate.yml"):
            path += "@refs/pull/7/head"
            return {"id": number, "path": path, "status": status, "conclusion": conclusion}

        class Server:
            def call(self, method, path, missing=False):
                asked.append(path)
                return {"workflow_runs": rows}

        for rows, expected in (
            ([], "pending"),
            ([run(1, path="other.yml")], "pending"),
            ([run(1, "in_progress", None)], "pending"),
            ([run(1)], "success"),
            ([run(1, conclusion="cancelled")], "failure"),
            ([run(1, conclusion="failure"), run(2)], "success"),
            ([run(3, conclusion="failure"), run(2)], "failure"),
        ):
            asked = []
            with self.subTest(rows), patch.object(services, "gitea", Server):
                self.assertEqual(services.check_state("abc", "push"), expected)
            self.assertIn("/repos/network/blueprint/actions/runs?head_sha=abc&event=push", asked[0])

    def test_merges_exactly_the_approved_commit_also_from_a_later_page(self):
        comments = [Blueprint.review(state="COMMENT")] * 50
        server = Blueprint(*comments, Blueprint.review())
        self.finish(server)
        self.assertEqual([body["head_commit_id"] for body in server.merges], ["head"])

    def test_a_stricter_server_is_waited_for_and_other_refusals_are_told(self):
        server = Blueprint(Blueprint.review())
        server.refusal = "Gitea: answered 405: Does not have enough approvals"
        with self.assertRaises(Waiting):
            self.finish(server)
        server.refusal = "Gitea: answered 405: The head branch is behind the base branch"
        with self.assertRaisesRegex(Stopped, "behind") as caught:
            self.finish(server)
        self.assertNotIsInstance(caught.exception, Waiting)

    def test_the_timer_merged_it_a_moment_earlier(self):
        for said in ("500: PullRequest[7] already merged", "404: not found"):
            server = Blueprint(Blueprint.review())

            def call(method, path, body=None, missing=False, server=server, said=said):
                if method == "POST":
                    server.pull = {"state": "closed", "merged": True}
                    raise Stopped(f"Gitea: answered {said}")
                return Blueprint.call(server, method, path, body, missing)

            server.call = call
            with self.subTest(said):
                self.finish(server)

    def test_two_merges_at_the_same_moment(self):
        """The timer's and this one: Git takes one of them, and the other has to look again."""
        server = Blueprint(Blueprint.review())
        server.refusal = "Gitea: answered 409: PushRejected: cannot lock ref 'refs/heads/main'"
        with self.assertRaises(Waiting):
            self.finish(server)

    def test_merged_by_a_person_is_followed_and_closed_is_refused(self):
        server = Blueprint()
        server.pull = {"state": "closed", "merged": True}
        self.finish(server)
        self.assertEqual(server.merges, [])
        server.pull = {"state": "closed", "merged": False}
        with self.assertRaisesRegex(Stopped, "closed without"):
            self.finish(server)


class Protection(unittest.TestCase):
    def test_what_jobs_and_flows_run_needs_an_independent_reviewer(self):
        doc = gitea.load()
        for repository in ("network/blueprint", "network/settings", "network/flows"):
            rule = doc[repository]["main"]
            self.assertGreaterEqual(rule["required_approvals"], 1)
            for field in (
                "enable_approvals_whitelist",
                "dismiss_stale_approvals",
                "ignore_stale_approvals",
                "block_admin_merge_override",
            ):
                self.assertTrue(rule[field], field)
            self.assertFalse(rule["enable_bypass_allowlist"])
            # Only the platform looks at the target of an approval and at the run behind a check.
            self.assertTrue(rule["enable_merge_whitelist"])
            self.assertEqual(rule["merge_whitelist_usernames"], ["bootstrap"])
            pushes = rule["enable_push"] and rule["push_whitelist_usernames"]
            self.assertEqual(pushes, repository == "network/flows" and ["netops-flows"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "branches.yml")
            path.write_text("network/settings: {main: {required_approvals: 0}}\n")
            with self.assertRaisesRegex(ValueError, "at least 1"):
                gitea.load(path)

    def test_a_stricter_live_rule_is_never_loosened(self):
        wanted = gitea.load()["network/settings"]["main"]
        live = wanted | {
            "rule_name": "main",
            "required_approvals": 2,
            "status_check_contexts": ["site / check", "netops / check"],
            "block_on_outdated_branch": True,
            "block_admin_merge_override": False,
        }
        calls, notes = gitea.plan(
            {"network/settings": {"main": wanted | {"block_on_outdated_branch": False}}},
            get=lambda method, path: [live],
        )
        self.assertEqual(
            calls,
            [
                (
                    "PATCH",
                    "/repos/network/settings/branch_protections/main",
                    {"block_admin_merge_override": True},
                )
            ],
        )
        self.assertEqual(
            [note.split()[2] for note in notes],
            ["block_on_outdated_branch", "required_approvals", "status_check_contexts"],
        )


if __name__ == "__main__":
    unittest.main()
