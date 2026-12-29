"""An installation that is cut off, upgraded, rolled back or restored, with real Git repositories in a temporary folder and
stand-ins for Docker, restic and the web part of Gitea. At the end: what the recovery gate refuses."""

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lab import release_recovery
from lab.recovery_check import isolated, read_fixture
from tools.setup import __main__ as command
from tools.setup import install, services, steps, upkeep, yours
from tools.setup.services import Stopped, Waiting

ROOT = Path(__file__).resolve().parents[1]


def git(folder, *args):
    who = ("-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "core.autocrlf=false")
    done = subprocess.run(["git", "-C", str(folder), *who, *args], capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(f"git {' '.join(args)}: {done.stderr}{done.stdout}")
    return done.stdout.strip()


def write(folder, files):
    for name, text in files.items():
        path = Path(folder, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


class Clock:
    """Time that only passes while somebody waits. `meanwhile` is what others do then."""

    now, meanwhile = 0, staticmethod(lambda: None)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.meanwhile()


class Forge:
    """Pull requests of network/blueprint on a bare repository, as Gitea answers about them."""

    def __init__(self, bare):
        self.bare, self.pulls, self.approved, self.refusal, self.results = bare, [], set(), "", {}

    def head(self, pull):
        return git(self.bare, "rev-parse", pull["branch"])

    def approve(self):
        """Somebody looks at what is open now and approves it."""
        self.approved |= {self.head(pull) for pull in self.pulls if not pull["merged"]}

    def merge(self, pull):
        head, main = self.head(pull), git(self.bare, "rev-parse", "main")
        if git(self.bare, "merge-base", main, head) != main:
            raise Stopped("Gitea: answered 405: The head branch is behind the base branch")
        made = git(self.bare, "commit-tree", f"{head}^{{tree}}", "-p", main, "-p", head, "-m", "Merge")
        git(self.bare, "update-ref", "refs/heads/main", made)
        pull["merged"] = True

    def shown(self, pull):
        return {
            "id": self.pulls.index(pull) + 1,
            "number": self.pulls.index(pull) + 1,
            "head": {"ref": pull["branch"], "sha": self.head(pull)},
            "base": {"ref": "main"},
            "user": {"login": "bootstrap"},
            "state": "closed" if pull["merged"] else "open",
            "merged": pull["merged"],
        }

    def call(self, method, path, body=None, missing=False):
        path = path.removeprefix("/repos/network/blueprint").split("?")[0]
        if path == "/pulls" and method == "GET":
            return [self.shown(pull) for pull in self.pulls if not pull["merged"]]
        if path == "/pulls":
            self.pulls.append({"branch": body["head"], "merged": False})
            return self.shown(self.pulls[-1])
        number, what = re.fullmatch(r"/(?:pulls|issues)/(\d+)/?(\w*)", path).groups()
        pull = self.pulls[int(number) - 1]
        if what == "merge":
            if self.refusal:
                refusal, self.refusal = self.refusal, ""
                raise Stopped(refusal)
            if body["head_commit_id"] != self.head(pull):
                raise AssertionError("not the approved commit")
            return self.merge(pull)
        if what == "reviews":
            head = self.head(pull)
            review = {"state": "APPROVED", "official": True, "stale": False, "dismissed": False}
            review |= {"commit_id": head, "user": {"login": "colleague"}}
            return [review] if head in self.approved else []
        return [] if what else self.shown(pull)

    def check_state(self, commit, event="pull_request"):
        return self.results.get(commit, "success")


class First(unittest.TestCase):
    """What a first installation makes only once: cut off at any moment, the same command goes on with it."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state/foundation"
        self.admin = self.state / "admin"
        self.cut = ""

    def step(self, what):
        if what == self.cut:
            self.cut = ""
            raise KeyboardInterrupt

    def test_the_key_of_the_secrets_store(self):
        """OpenBao shows it once."""
        told = '{"recovery_keys_b64": ["a2V5"], "root_token": "s.first"}'
        store = services.Vault()

        def inside(service, *words, env=None, data=None, check=True):
            match words:
                case ("bao", "status", _):
                    return json.dumps({"initialized": self.initialized})
                case ("wget", *_):
                    return "{}"
                case ("sh", "-c", text):
                    self.assertRegex(text, "^umask 077; bao operator init .* > /tmp/init.json$")
                    self.initialized, self.memory, self.valid = True, told, True
                    self.step("made")
                case ("cat", "/tmp/init.json"):
                    return self.memory
                case ("bao", "token", "lookup"):
                    self.step("saved")
                    return "s.first" if self.valid else ""
                case ("bao", "token", "revoke", "-self"):
                    self.assertTrue(self.valid)
                    self.valid = False
                    self.step("revoked")
                case ("rm", "/tmp/init.json"):
                    self.memory = ""
                case _:
                    raise AssertionError(words)

        with (
            patch.object(services, "inside", inside),
            patch.object(store, "file", self.admin / "openbao-recovery.json"),
        ):
            for cut in ("made", "saved", "revoked"):
                self.initialized, self.memory, self.valid = False, "", False
                store.file.unlink(missing_ok=True)
                with self.subTest(cut):
                    self.cut = cut
                    with self.assertRaises(KeyboardInterrupt):
                        store.initialize()
                    store.initialize()
                    store.initialize()
                    self.assertEqual(json.loads(store.file.read_text()), {"keys": ["a2V5"]})
                    self.assertEqual((self.memory, self.valid), ("", False), "the first token is gone")
            self.initialized = False
            with self.assertRaisesRegex(Stopped, "Restore it; do not start a new one"):
                store.initialize()

    def test_the_first_login_of_the_git_server(self):
        """Gitea prints it when it makes the account; a file that goes missing later is somebody's decision."""
        changes = []

        class Gitea:
            def call(self, method, path, body=None, missing=False):
                if method != "GET":
                    changes.append((path, body))
                return {}

        for used, changed in ((False, 1), (True, 0)):
            changes.clear()
            with (
                self.subTest(used=used),
                patch.multiple(services, ADMIN=self.admin),
                patch.multiple(
                    install,
                    ADMIN=self.admin,
                    ROOT=self.root,
                    gitea=Gitea,
                    in_use=lambda used=used: used,
                    sql=lambda *args: None,
                    git=lambda *args: "",
                    _gitea_user=lambda *args: "",
                    _only_token=lambda *args: None,
                    _gitea_token=lambda *args: "token\n",
                ),
                patch.object(yours, "start"),
            ):
                install.git_server()
            made = [body for path, body in changes if path == "/admin/users/bootstrap"]
            self.assertEqual(len(made), changed)
            if changed:
                self.assertEqual(
                    made[0]["password"], (self.admin / "gitea-bootstrap").read_text().strip()
                )
                (self.admin / "gitea-bootstrap").unlink()

    def test_a_first_push_that_gitea_did_not_note(self):
        """Git has the branch then, and Gitea takes the repository for empty: nothing could ever be proposed."""
        for heals in (True, False):
            pushed = []

            def git(*args, pushed=pushed):
                if args[0] == "push":
                    pushed.append(args[-1])

            def call(method, path, missing, pushed=pushed, heals=heals):
                return {} if heals and pushed else None

            with (
                self.subTest(heals=heals),
                patch.multiple(
                    install,
                    git=git,
                    gitea=lambda call=call: SimpleNamespace(call=call),
                    time=SimpleNamespace(sleep=lambda seconds: None),
                ),
            ):
                if heals:
                    install._listed("network/blueprint")
                    install._listed("network/blueprint")
                else:
                    with self.assertRaisesRegex(Stopped, "does not list the branch main"):
                        install._listed("network/blueprint")
                self.assertEqual(pushed, ["FETCH_HEAD:refs/heads/setup", ":refs/heads/setup"])

    def foundation(self, *words, docker=""):
        """automation/foundation.sh with a stand-in for Docker."""
        for name in ("automation/foundation.sh", "deploy/compose/generate-env.sh"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, self.root / name)
        (self.root / "bin").mkdir(exist_ok=True)
        for name, body in (
            ("curl", ""),
            ("docker", f'echo "$*" >> "{self.root}/calls"\n{docker}'),
        ):
            tool = self.root / "bin" / name
            tool.write_text(f"#!/bin/sh\n{body}\n")
            tool.chmod(0o755)
        return subprocess.Popen(
            ["/bin/sh", "automation/foundation.sh", *words],
            cwd=self.root,
            env={"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    # Knows the local engine and stops where the services would start.
    LOCAL = 'case "$*" in "context "*) echo unix:///run/docker.sock ;; *" config "*) exit 1 ;; esac'

    @unittest.skipUnless(sys.platform == "linux", "runs the shell script")
    def test_the_passwords_between_the_services(self):
        file = self.state / "compose.env"
        write(self.state, {".env": "PG_ADMIN=half"})
        said, _ = self.foundation("init", docker=self.LOCAL).communicate(timeout=60)
        self.assertTrue(file.exists(), said)
        made = file.read_text()
        self.assertRegex(made, r"(?s)^PG_ADMIN=\w{72}\n.*\nOPENBAO_SEAL_KEY=.*\nCOMPOSE_PROJECT_NAME=")
        self.assertFalse((self.state / ".env").exists())
        said, _ = self.foundation("init", docker=self.LOCAL).communicate(timeout=60)
        self.assertIn("Already initialized", said)
        self.assertEqual(file.read_text(), made)

    @unittest.skipUnless(sys.platform == "linux", "runs the shell script")
    def test_a_newer_version_adds_a_password_while_the_onboarding_writes_another_value(self):
        file = self.state / "compose.env"
        project = "COMPOSE_PROJECT_NAME=netops-poc-" + "0" * 16
        write(self.state, {"compose.env": f"PG_ADMIN=x\n{project}\n"})
        with patch.object(services.Settings, "path", file):
            with services.settings.alone():
                going = self.foundation("keys", docker=self.LOCAL)
                with self.assertRaises(subprocess.TimeoutExpired):
                    going.wait(1)
                services.replace(file, file.read_text() + "BACKUP_FOLDER=/mnt/share\n")
            said, _ = going.communicate(timeout=60)
            self.assertEqual(going.returncode, 0, said)
            self.assertRegex((self.root / "calls").read_text(), r"^context inspect .*$")
            self.assertIn("added HEALTH_TOKEN to compose.env", said)
            self.assertNotIn("PG_ADMIN", said)
            self.assertEqual(services.settings.get("BACKUP_FOLDER"), "/mnt/share")
            self.assertEqual(services.settings.get("PG_ADMIN"), "x")
            self.assertRegex(services.settings.get("HEALTH_TOKEN"), "^[0-9a-f]{48}$")

    @unittest.skipUnless(sys.platform == "linux", "runs the shell script")
    def test_the_administrators_of_netdisco_and_gitea(self):
        file = self.admin / "netdisco-admin"
        project = "COMPOSE_PROJECT_NAME=netops-poc-" + "0" * 16
        write(self.state, {"compose.env": project + "\n"})
        said, _ = self.foundation(
            "admin", "netdisco", docker=self.LOCAL + '\ncase "$*" in *nd-backend*) exit 1 ;; esac'
        ).communicate(timeout=60)
        self.assertFalse(file.exists(), "Netdisco did not answer, so there is no such login")
        keep = f'\ncase "$*" in *nd-backend*) printf %s "$ND_PASS" > "{self.root}/made" ;; esac'
        said, _ = self.foundation("admin", "netdisco", docker=self.LOCAL + keep).communicate(timeout=60)
        self.assertRegex(file.read_text(), r"^\w{20,}$", said)
        self.assertEqual(file.read_text(), (self.root / "made").read_text())
        self.foundation("admin", "gitea", docker=self.LOCAL).communicate(timeout=60)
        self.assertIn("--email bootstrap@netops.internal", (self.root / "calls").read_text())


@unittest.skipUnless(sys.platform == "linux", "needs Linux file locks")
class Upgrade(unittest.TestCase):
    """The version that runs goes on until somebody approved the new one; then one backup; then the installation."""

    FILES = {
        ".gitignore": "state/\n",
        "setup.sh": "one\n",
        "tools/a.py": "one\n",
        "automation/job.yml": "one\n",
        "gitops/netbox/roles.yml": "shipped\n",
        "standards/contexts/global.yml": "ntp: shipped\n",
        "standards/ports/edge.j2": "edge\n",
        "examples/access.yml": "people: {}\nviewers: []\nservices: {}\n",
    }
    STAGES = ("Starting the services", "Git server", "NetBox logins", "Jobs", "Backups")

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.root, self.work = base / "netops", base / "work"
        self.code, self.own = base / "blueprint.git", base / "settings.git"
        for bare in (self.code, self.own):
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")
        self.release(self.FILES)
        subprocess.run(["git", "clone", "-q", str(self.work), str(self.root)], check=True)
        self.state = self.root / "state"
        self.state.mkdir()
        self.clock, self.forge = Clock(), Forge(self.code)
        self.ran, self.backups, self.breaks = [], [], ""
        self.person = "jdoe"  # who gives the commands
        for target, name, value in (
            *((module, "ROOT", self.root) for module in (services, install, upkeep)),
            *((module, "STATE", self.state) for module in (services, install, upkeep)),
            *((module, "GITEA_REPO", str(self.code)) for module in (services, install)),
            *((module, "stored", lambda name: "") for module in (services, yours)),
            (services, "LOG", self.state / "setup.log"),
            (services, "gitea", lambda: self.forge),
            (services, "sql", lambda *query: []),
            (services, "ask_proposer", lambda: self.person),
            (install, "_git_admin", lambda: None),
            (services, "check_state", self.forge.check_state),
            (services, "time", self.clock),
            (services.Settings, "path", self.state / "compose.env"),
            (yours, "LOCAL", self.state / "settings.git"),
            (yours, "home", lambda: type("Home", (), {"remote": str(self.own), "login": ""})),
            (install, "INSTALLED", self.state / "installed"),
            (install, "PREVIOUS", self.state / "previous"),
            (install, "UPGRADE", self.state / "upgrade.json"),
            (install, "backup", self.backup),
            (install, "script", self.script),
            (install, "services", self.stage(self.STAGES[0])),
            (install, "web", lambda app: app),
            (
                install,
                "STAGES",
                (*((t, self.stage(t)) for t in self.STAGES), ("Version in Git", install.version)),
            ),
        ):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        write(
            self.root,
            {"automation/access.yml": "people: {mine: {operator: mine}}\nviewers: []\nservices: {}\n"},
        )
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "Settings of this installation")
        git(self.root, "push", "-q", str(self.code), "HEAD:refs/heads/main")
        yours.start({"standards/contexts/global.yml": "ntp: mine\n"})
        self.settings({"standards/contexts/global.yml": "ntp: mine\n"})
        self.quiet(install.merged)
        self.installed = self.main()
        install.INSTALLED.write_text(install._code())

    def stage(self, title):
        def run():
            self.ran.append(title)
            if self.breaks == title:
                self.breaks = ""
                raise Stopped("no answer")

        return run

    def script(self, *command):
        self.assertEqual(command, ("foundation.sh", "keys"))
        self.passwords = git(self.root, "rev-parse", "HEAD")

    def backup(self, *, upgrade):
        self.assertTrue(upgrade)
        with upkeep.alone() as free:
            self.assertFalse(free, "nothing else runs during the backup")
        noted = install.PREVIOUS.read_text().strip()
        self.backups.append({"previous": noted, "main": self.main(), "ran": list(self.ran)})
        return f"{len(self.backups):064x}"

    def main(self):
        return git(self.code, "rev-parse", "main")

    def release(self, files):
        write(self.work, files)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "Work release")

    def settings(self, files):
        """What sync does with a merged setting: it goes on top of the code."""
        with tempfile.TemporaryDirectory() as work:
            subprocess.run(["git", "clone", "-q", str(self.code), work], check=True)
            write(work, files)
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "Settings")
            git(work, "push", "-q", "origin", "HEAD:refs/heads/main")

    def file(self, name):
        return (self.root / name).read_text().strip()

    def quiet(self, act, *args):
        self.said = io.StringIO()
        with redirect_stdout(self.said):
            return act(*args)

    def installs(self):
        """sh setup.sh install"""
        while not self.quiet(install.install):
            pass

    def upgrade(self):
        """sh setup.sh upgrade"""
        with patch.object(install, "_release_source"):
            self.quiet(install.fetch)
        self.installs()

    def noted(self):
        return json.loads(install.UPGRADE.read_text()) if install.UPGRADE.exists() else {}

    def test_nothing_changes_here_before_somebody_approved_it(self):
        self.release({"tools/a.py": "two\n"})

        def others():
            with upkeep.alone() as free:
                self.assertTrue(free, "the timers go on while this waits for a person")

        self.clock.meanwhile = others
        with self.assertRaisesRegex(Waiting, "approval"):
            self.upgrade()
        self.assertEqual((self.ran, self.backups, self.main()), ([], [], self.installed))
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.installed)
        self.assertEqual(self.file("tools/a.py"), "one")
        self.assertEqual(self.noted(), {})
        self.assertEqual(git(self.root, "status", "--porcelain"), "")

    def test_a_command_says_that_it_waits_for_another_run(self):
        def command():
            with upkeep.alone(wait=True) as free:
                return free

        said = io.StringIO()
        with ThreadPoolExecutor() as pool, redirect_stdout(said):
            with upkeep.alone():
                waits = pool.submit(command)
                end = time.monotonic() + 30
                while "waiting for it" not in said.getvalue() and time.monotonic() < end:
                    time.sleep(0.01)
                self.assertFalse(waits.done())
            self.assertTrue(waits.result(30))
        self.assertIn("Another run is busy here", said.getvalue())

    def test_a_late_approval_goes_on_with_the_same_proposal(self):
        self.release({"tools/a.py": "two\n"})
        with self.assertRaises(Waiting):
            self.upgrade()
        proposed = self.forge.head(self.forge.pulls[0])
        self.assertIn("\nStarted by: jdoe\n", git(self.code, "log", "-1", "--format=%B", proposed))
        self.forge.approve()
        self.person = "ann"  # a colleague goes on with it: whose proposal it is does not change
        self.upgrade()
        self.assertEqual([self.forge.head(pull) for pull in self.forge.pulls], [proposed])
        # The backup is of the old version, complete: nothing was merged or started yet.
        self.assertEqual(
            self.backups, [{"previous": self.installed, "main": self.installed, "ran": []}]
        )
        self.assertEqual(self.ran, list(self.STAGES))
        self.assertEqual((self.file("tools/a.py"), self.noted()), ("two", {}))
        self.installs()
        self.assertEqual(len(self.backups), 1, "nothing new, no backup")

    def test_an_upgrade_that_stopped_half_way_keeps_its_way_back(self):
        self.release({"tools/a.py": "two\n"})
        self.clock.meanwhile = self.forge.approve
        self.breaks = "Jobs"
        with self.assertRaisesRegex(Stopped, "no answer"):
            self.upgrade()
        first = self.noted()
        self.assertEqual((first["snapshot"], first["previous"]), (f"{1:064x}", self.installed))
        self.settings({"gitops/netbox/roles.yml": "mine\n"})
        self.breaks = "Backups"
        with self.assertRaisesRegex(Stopped, "no answer"):
            self.installs()
        # The repair is a newer version still.
        self.release({"tools/a.py": "three\n"})
        self.upgrade()
        self.assertEqual(len(self.backups), 1)
        self.assertEqual(
            (self.file("tools/a.py"), self.file("gitops/netbox/roles.yml")), ("three", "mine")
        )
        self.assertEqual(self.noted(), {}, "it is finished")

    def test_a_version_taken_out_of_git_half_way_keeps_its_way_back_too(self):
        self.release({"tools/a.py": "two\n"})
        self.clock.meanwhile = self.forge.approve
        self.breaks = "Jobs"
        with self.assertRaisesRegex(Stopped, "no answer"):
            self.upgrade()
        first = self.noted()
        self.settings(
            {"tools/a.py": "one\n"}
        )  # somebody reverted it; the databases are the new version's
        self.quiet(install.safeguard)
        self.assertEqual((self.noted(), len(self.backups)), (first, 1))

    def test_no_command_starts_a_version_that_waits(self):
        self.assertFalse(install.waits())
        write(self.root, {"tools/a.py": "two\n"})
        git(self.root, "commit", "-qam", "A newer version")
        self.assertTrue(install.waits())
        commands = (["address", "a.example"], ["flows"], ["onboard"], ["onboard", "--answers", "x"])
        for arguments in (*commands, ["okta", "on"], ["okta", "off"]):
            with self.subTest(arguments), self.assertRaisesRegex(Stopped, "waits in this folder"):
                command.main(arguments)
        with patch.dict("tools.setup.okta.COMMANDS", status=lambda: None):
            self.assertEqual(command.main(["okta", "status"]), 0)
        install.UPGRADE.write_text(json.dumps({"target": install._code()}))
        self.assertFalse(install.waits(), "approved, and its installation has begun")

    def test_a_merged_version_installed_days_later_gets_a_fresh_backup(self):
        self.release({"tools/a.py": "two\n"})
        self.clock.meanwhile = self.forge.approve
        with (
            patch.object(install, "follow", side_effect=KeyboardInterrupt),
            patch.object(services, "follow", side_effect=KeyboardInterrupt),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.upgrade()
        self.assertEqual((len(self.backups), self.ran), (1, []))
        noted = self.noted()
        self.assertNotIn("target", noted)
        old = datetime.fromisoformat(noted["time"]) - timedelta(days=2)
        install.UPGRADE.write_text(json.dumps(noted | {"time": old.isoformat()}))
        self.upgrade()
        self.assertEqual([row["previous"] for row in self.backups], [self.installed] * 2)
        self.assertEqual(self.backups[1]["ran"], [], "before anything of the new version started")

    def test_an_installation_ends_what_the_last_comparison_said(self):
        notes = self.state / "upkeep.json"
        kept = {"backup": {"done": "2026-12-29T02:00:00+00:00"}}
        notes.write_text(json.dumps(kept | {"drift": {"problem": "not as in Git", "tried": "x"}}))
        with patch.object(upkeep, "NOTES", notes):
            self.installs()
        self.assertEqual(json.loads(notes.read_text()), kept)

    def test_a_version_merged_in_the_browser_is_backed_up_before_it_is_installed(self):
        """Also one that only brings other jobs."""
        self.release({"automation/job.yml": "two\n"})
        with self.assertRaises(Waiting):
            self.upgrade()
        self.forge.merge(self.forge.pulls[0])
        merged = self.main()
        self.assertFalse(self.quiet(install.install), "the new version has to go on")
        self.assertEqual((self.file("automation/job.yml"), self.backups, self.ran), ("two", [], []))
        self.installs()
        self.assertEqual(self.backups, [{"previous": self.installed, "main": merged, "ran": []}])

    def test_settings_are_no_upgrade_and_a_job_is_one(self):
        self.settings({"gitops/netbox/roles.yml": "mine\n", "standards/contexts/site-a.yml": "x: 1\n"})
        self.quiet(install.merged)  # sh setup.sh apply
        self.installs()
        self.assertEqual((self.backups, self.ran), ([], list(self.STAGES)))
        self.clock.meanwhile = self.forge.approve
        self.release({"automation/job.yml": "two\n"})
        self.upgrade()
        self.assertEqual(len(self.backups), 1)

    def test_a_marker_of_an_older_version_is_understood(self):
        folders = ("deploy", "tools", "apps", "packages", "gitops")
        self.settings({f"{name}/x": "x\n" for name in folders})
        self.quiet(install.merged)
        old = git(self.root, "rev-parse", *(f"HEAD:{name}" for name in folders)) + "\n"
        install.INSTALLED.write_text(old)
        self.settings({"gitops/netbox/roles.yml": "mine\n"})
        self.assertTrue(install._installed(self.fetched()), "a setting")
        self.settings({"apps/x": "y\n"})
        self.assertFalse(install._installed(self.fetched()))

    def fetched(self):
        git(self.root, "fetch", "-q", str(self.code), "main")
        return git(self.root, "rev-parse", "FETCH_HEAD")

    def test_a_folder_that_an_older_version_brought_ahead_is_proposed_first(self):
        """The version before this one merged the release into this folder and then started the new setup.sh."""
        self.release({"tools/a.py": "two\n"})
        git(self.root, "pull", "-q", "--no-edit", "--no-rebase", "origin", "main")
        with self.assertRaises(Waiting):
            self.installs()
        self.assertEqual((self.ran, self.backups), ([], []))
        self.assertEqual(
            self.passwords,
            git(self.root, "rev-parse", "HEAD"),
            "the upkeep reads the Compose files here",
        )
        self.forge.approve()
        self.installs()
        self.assertEqual([row["previous"] for row in self.backups], [self.installed])
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.main())

    def test_a_newer_release_replaces_one_that_its_checks_refused(self):
        self.release({"tools/a.py": "broken\n"})
        git(self.root, "pull", "-q", "--no-edit", "--no-rebase", "origin", "main")

        def check_state(commit, event="pull_request"):
            command = ["git", "grep", "-q", "broken", commit, "--", "tools"]
            found = subprocess.run(command, cwd=self.code, capture_output=True)
            return "success" if found.returncode else "failure"

        self.enterContext(patch.object(services, "check_state", check_state))
        self.clock.meanwhile = self.forge.approve
        for _ in range(2):
            with self.assertRaisesRegex(Stopped, "checks of pull request 1 failed"):
                self.installs()
        self.release({"tools/a.py": "two\n"})
        self.upgrade()
        self.assertEqual((len(self.forge.pulls), len(self.backups)), (1, 1))
        self.assertEqual(self.file("tools/a.py"), "two")
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.main())
        self.assertEqual(yours._shipped(), git(self.work, "rev-parse", "main"))

    def test_an_unpacked_version_is_one_too(self):
        git(self.root, "remote", "remove", "origin")
        write(self.root, {"tools/a.py": "two\n"})
        self.clock.meanwhile = self.forge.approve
        self.installs()
        self.assertEqual((len(self.backups), self.file("tools/a.py")), (1, "two"))
        self.assertEqual(yours._shipped(), git(self.root, "rev-parse", "HEAD^2^2"))

    def test_code_changed_on_both_sides_stops_before_anything_changed(self):
        self.settings({"automation/job.yml": "ours\n"})
        self.quiet(install.merged)
        self.release({"automation/job.yml": "theirs\n", "tools/a.py": "two\n"})
        with self.assertRaisesRegex(Stopped, r"Nothing was changed.*\n  automation/job.yml$"):
            self.upgrade()
        self.assertEqual((self.file("automation/job.yml"), self.file("tools/a.py")), ("ours", "one"))
        self.assertEqual((self.forge.pulls, git(self.root, "status", "--porcelain")), ([], ""))

    def test_your_settings_stay_and_the_shipped_ones_are_known(self):
        self.release(
            {"standards/contexts/global.yml": "ntp: newer\n", "standards/ports/edge.j2": "new\n"}
        )
        self.clock.meanwhile = self.forge.approve
        with patch.object(install, "_release_source"):
            self.quiet(install.fetch)
        self.assertIn("Yours stay", self.said.getvalue())
        self.assertIn("\n  standards/contexts/global.yml\n", self.said.getvalue())
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: mine")
        self.assertEqual(self.file("standards/ports/edge.j2"), "new")
        yours.fetch(yours.home())
        self.assertEqual(yours._shipped(), git(self.work, "rev-parse", "main"))
        with patch.object(install, "_release_source"):
            self.quiet(install.fetch)
        self.assertEqual(len(self.forge.pulls), 1, "it is there")

    def test_a_failed_check_is_made_again_for_the_next_try(self):
        self.release({"tools/a.py": "two\n"})
        with self.assertRaises(Waiting):
            self.upgrade()
        failed = self.forge.head(self.forge.pulls[0])
        self.forge.results[failed] = "failure"
        self.forge.approve()
        self.clock.meanwhile = self.forge.approve
        self.upgrade()
        self.assertEqual(len(self.forge.pulls), 1)
        self.assertNotEqual(self.forge.head(self.forge.pulls[0]), failed)

    def test_a_refused_merge_gets_a_fresh_backup_the_next_time(self):
        self.release({"tools/a.py": "two\n"})
        self.clock.meanwhile = self.forge.approve
        self.forge.refusal = "Gitea: answered 405: The head branch is behind the base branch"
        with self.assertRaisesRegex(Stopped, "behind"):
            self.upgrade()
        self.assertEqual((self.main(), self.ran), (self.installed, []))
        self.settings({"gitops/netbox/roles.yml": "mine\n"})
        before = self.main()
        self.upgrade()
        self.assertEqual([row["previous"] for row in self.backups], [self.installed, before])
        self.assertEqual(self.file("gitops/netbox/roles.yml"), "mine")

    def test_without_a_backup_nothing_is_merged(self):
        self.release({"tools/a.py": "two\n"})
        self.clock.meanwhile = self.forge.approve
        with (
            patch.dict(os.environ, NETOPS_NO_BACKUP="1"),
            patch.object(install, "backup", side_effect=Stopped("no space")),
            self.assertRaisesRegex(Stopped, "recovery backup failed"),
        ):
            self.upgrade()
        self.assertEqual((self.main(), self.ran, self.noted()), (self.installed, [], {}))
        self.assertFalse(install.PREVIOUS.exists())

    def test_answers_of_an_unfinished_onboarding_stop_nothing(self):
        self.assertEqual(yours.DRAFTS, (steps.ONBOARDING, steps.MAPPING))
        write(self.root, dict.fromkeys(yours.DRAFTS, "mine: 1\n"))
        self.release({"tools/a.py": "two\n"})
        self.clock.meanwhile = self.forge.approve
        self.upgrade()
        self.quiet(install.merged)
        self.assertEqual({self.file(name) for name in yours.DRAFTS}, {"mine: 1"})
        with self.assertRaises(AssertionError):
            git(self.code, "show", f"main:{yours.DRAFTS[0]}")
        write(self.root, {"inventory/other.yml": "x\n"})
        for act in (install.merged, install.install):
            with self.subTest(act), self.assertRaisesRegex(Stopped, "not committed"):
                self.quiet(act)

    def test_stopped_services_are_started_first_in_a_version_that_was_approved(self):
        gone = self.code.rename(self.code.with_name("stopped"))

        def start():
            self.ran.append("start")
            gone.rename(self.code)

        with patch.object(install, "services", start):
            self.installs()
        self.assertEqual(self.ran, ["start", *self.STAGES])
        self.assertIn(
            "[0/6] Starting the services", self.said.getvalue()
        )  # up to 20 minutes after a restore
        self.ran.clear()
        self.release({"tools/a.py": "two\n"})
        git(self.root, "pull", "-q", "--no-edit", "--no-rebase", "origin", "main")
        gone = self.code.rename(self.code.with_name("stopped"))
        with patch.object(install, "services", start), self.assertRaises(Stopped):
            self.installs()
        self.assertEqual(self.ran, [])

    def test_a_first_installation_goes_on_wherever_it_stopped(self):
        """There is nothing to go back to yet, and before "Git server" there is not even a repository to compare with."""
        install.INSTALLED.unlink()
        main = git(self.code, "rev-parse", "main")
        for title in ("Starting the services", "Git server", "NetBox logins", "Backups"):
            with self.subTest(title):
                self.ran.clear()
                self.breaks = title
                if title == "Git server":
                    git(self.code, "update-ref", "-d", "refs/heads/main")
                with self.assertRaisesRegex(Stopped, "no answer"):
                    self.installs()
                self.assertEqual(self.ran[-1], title)
                git(self.code, "update-ref", "refs/heads/main", main)
        self.assertFalse(install.INSTALLED.exists())
        self.ran.clear()
        self.installs()
        self.assertEqual((self.ran, self.backups), (list(self.STAGES), []))
        self.assertTrue(install._installed())


class Server:
    """Docker and restic as upkeep sees them. A volume holds a text; a backup is a folder with files, and such volumes."""

    PASSWORD = "synthetic"

    def __init__(self, folder):
        self.folder, self.volumes, self.composed = folder, {}, []
        self.snapshots, self.unreadable, self.cut = [], "", ""
        self.busy, self.asked = (
            None,
            [],
        )  # how often the lock is looked at until it is free; None: no runner

    def step(self, what):
        """Ctrl+C, a lost share or a power cut at this moment."""
        if self.cut and what.startswith(self.cut):
            self.cut = ""
            raise KeyboardInterrupt

    def take(self, root, previous=""):
        """A backup of this installation; one for an upgrade knows the commit that ran before it."""
        number = len(self.snapshots) + 1
        files = self.folder / f"files-{number}"
        kept = shutil.ignore_patterns(*upkeep.NOT_KEPT, "upkeep.lock")
        shutil.copytree(root, files, symlinks=True, ignore=kept)
        volumes = {name.split("_")[1]: text for name, text in self.volumes.items()}
        stage = {"volumes": "\n".join(volumes) + "\n", "netbox.dump": f"netbox {number}"}
        write(files / "state/backup-stage", stage)
        if previous:
            write(files / "state", {"previous": previous + "\n"})
        self.snapshots.append(
            {
                "id": f"{number:064x}"[::-1],
                "time": f"2030-01-0{number}T12:00:00.123456789Z",
                "files": files,
                "volumes": volumes,
                "previous": previous,
            }
        )
        return self.snapshots[-1]["id"]

    def restic(self, *args, where=None, password=None, mounts=(), output=None, check=True):
        if password != self.PASSWORD:
            raise Stopped(f"The backups in {where} have another password")
        match args:
            case ("snapshots", "--json", "--tag", "pre-upgrade", "--host", "netops"):
                found = [row for row in self.snapshots if row["previous"]]
            case ("snapshots", "--json", "latest"):
                found = self.snapshots[-1:]
            case ("snapshots", "--json", name):
                found = [row for row in self.snapshots if row["id"] == name]
            case ("restore", "--quiet", source, "--target", "/restore"):
                name, path = source.split(":")
                self.read(name, path, mounts)
                return ""
            case ("dump", name, "/backup/files/state/previous"):
                return self.row(name)["previous"]
            case ("dump", name, path):
                self.read(name, path, ())
                return ""
            case ("ls", "--json", name, top):
                paths = [top, *(f"{top}/{volume}" for volume in self.row(name)["volumes"])]
                rows = ({"struct_type": "node", "path": path, "type": "dir"} for path in paths)
                return "\n".join(map(json.dumps, rows))
            case _:
                raise AssertionError(args)
        return json.dumps([{key: row[key] for key in ("id", "time")} for row in found])

    def row(self, name):
        return next(row for row in self.snapshots if row["id"] == name)

    def read(self, name, path, mounts):
        if path == self.unreadable:
            raise Stopped("ciphertext verification failed")
        for mount in mounts:
            here, _, there = mount.partition(":/restore")
            if path == "/backup/files":
                shutil.copytree(self.row(name)["files"], here, symlinks=True, dirs_exist_ok=True)
            elif here not in self.volumes:
                raise AssertionError(f"{here} does not exist")
            else:
                self.step("read volumes")
                self.volumes[here] = self.row(name)["volumes"][there.strip("/")]

    def run(self, *command, **more):
        if command[0] != "docker":
            return services.run(*command, **more)
        self.asked.append(" ".join(command[1:]))
        match command[1:]:
            case ("container", "ls", *_, "label=com.docker.compose.service=runner"):
                return "" if self.busy is None else "c1"
            case ("logs", _):
                self.busy -= 1
                return "" if self.busy > 0 else "held"
            case ("inspect", _, "{{.State.Running}} {{.State.ExitCode}}", _):
                return "true 0" if self.busy < 5 else "false 1"
            case ("inspect", *_) | ("rm", "-f", _) | ("run", "-d", *_):
                return "image"
            case (kind, "ls", *_, label):
                mine = [name for name in self.volumes if name.startswith(label.split("=")[-1] + "_")]
                return "\n".join(mine if kind == "volume" else [])
            case ("volume", "rm", *names):
                for name in names:
                    self.step("volume rm")
                    del self.volumes[name]
            case ("volume", "create", *_, name):
                self.step("volume create")
                self.volumes[name] = ""
            case ("run", *_, "/restore"):
                pass  # the owner of the files
            case _:
                raise AssertionError(command)

    def compose(self, *args, source=None, **more):
        self.step(" ".join(args))
        files = services.settings.folder / "deploy/compose/compose.yaml"
        self.composed.append((" ".join(args), files.read_text(), source and source.read()))
        return ""


@unittest.skipUnless(sys.platform == "linux", "needs Linux file locks and modes")
class Restore(unittest.TestCase):
    """Back to a backup: what can fail comes first, and what was cut off goes on with the same command."""

    PROJECT = "netops-poc-" + "0" * 16
    CUTS = (
        "volume rm",
        "volume create",
        "read volumes",
        "up -d --wait postgres",
        "exec -T postgres pg_restore",
        "store",
        "down",
        "rename",
    )

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.root, self.backups = self.base / "netops", self.base / "backups"
        self.state = self.root / "state"
        write(self.backups, {"config": ""})
        self.server, self.installed = Server(self.backups), []
        for target, name, value in (
            *((module, "ROOT", self.root) for module in (services, upkeep, command)),
            *((module, "STATE", self.state) for module in (services, upkeep)),
            (services, "stored", lambda name: ""),
            (services, "LOG", self.base / "setup.log"),
            (services.Settings, "path", self.state / "foundation/compose.env"),
            (upkeep, "RESTORING", self.state / "restoring.json"),
            (upkeep, "UPGRADE", self.state / "upgrade.json"),
            (upkeep, "restic", self.server.restic),
            (upkeep, "run", self.server.run),
            (upkeep, "compose", self.server.compose),
            (upkeep, "sql", lambda *query: self.server.compose("psql", *query)),
            (upkeep, "_restore_store", lambda snapshot: self.server.step("store")),
            (command.subprocess, "call", self.installs),
        ):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        self.one = self.version("one", self.root)
        self.server.volumes = {f"{self.PROJECT}_git": "git one", f"{self.PROJECT}_media": "media one"}

    def version(self, name, folder):
        """An installation of version `name`, committed."""
        write(
            folder,
            {
                ".gitignore": "state/\n",
                "setup.sh": f"{name}\n",
                "tools/a.py": f"{name}\n",
                "deploy/compose/compose.yaml": f"{name}\n",
                "deploy/compose/postgres/databases": "database netbox netbox\n",
                "inventory/onboarding.yml": "networks: []\n",
                f"only-in-{name}": f"{name}\n",
                "state/foundation/compose.env": (
                    f"COMPOSE_PROJECT_NAME={self.PROJECT}\nBACKUP_PASSWORD={Server.PASSWORD}\nBACKUP_FOLDER={self.backups}\n"
                    "EDGE_LAN_ADDRESS=192.0.2.1\nEDGE_TAILNET_ADDRESS=192.0.2.2\n"
                ),
                "state/foundation/initialized": "",
                f"state/foundation/{name}": "",
                "state/installed": f"{name}\n",
                "state/venv/python": "the installer's own\n",
                "state/setup.log": "log\n",
            },
        )
        if not (folder / ".git").exists():
            git(folder, "init", "-q", "-b", "main")
        git(folder, "add", "-A")
        git(folder, "commit", "-q", "-m", name)
        return git(folder, "rev-parse", "HEAD")

    def upgrade(self):
        (self.root / "only-in-one").unlink()
        self.two = self.version("two", self.root)
        self.server.volumes = dict.fromkeys(self.server.volumes, "migrated")

    def installs(self, words, cwd):
        self.installed.append((words, self.seen()))
        return 0

    def seen(self):
        """Which version every file is of."""
        names = ("setup.sh", "tools/a.py", "deploy/compose/compose.yaml", "only-in-one", "only-in-two")
        return [(self.root / n).read_text().strip() for n in names if (self.root / n).exists()]

    def go(self, *words, answer="yes"):
        self.said = io.StringIO()
        with patch("builtins.input", return_value=answer), redirect_stdout(self.said):
            return command.main(list(words))

    def back(self):
        """Everything is as it was, and nothing of the way there is left."""
        self.assertEqual(self.seen(), ["one"] * 4)
        self.assertEqual(self.installed, [(["sh", "setup.sh", "install"], ["one"] * 4)])
        self.assertEqual(
            self.server.volumes,
            {f"{self.PROJECT}_git": "git one", f"{self.PROJECT}_media": "media one"},
        )
        # Loaded by the backup's own version, from its own dump.
        loaded = [row for row in self.server.composed if "pg_restore" in row[0]]
        self.assertEqual(loaded[-1][1:], ("one\n", b"netbox 1"))
        self.assertEqual(
            {path.name for path in self.state.iterdir()},
            {"foundation", "installed", "venv", "setup.log", "upkeep.lock"},
        )
        self.assertEqual(
            {path.name for path in (self.state / "foundation").iterdir()},
            {"compose.env", "compose.lock", "one"},
            "no `initialized`: the volumes that are not in a backup are made again",
        )
        self.assertEqual((self.state / "venv/python").read_text(), "the installer's own\n")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")

    def cuts(self, start, steps):
        """The same start every time, cut off at every step after the first thing was removed; `rename` is while the files
        change places."""
        pristine, volumes = self.base / "pristine", dict(self.server.volumes)
        self.root.rename(pristine)
        for cut in steps:
            shutil.rmtree(self.root, ignore_errors=True)
            shutil.copytree(pristine, self.root, symlinks=True)
            self.server.volumes, self.server.cut = dict(volumes), cut
            self.installed.clear()
            move, moved = shutil.move, []

            def rename(old, new, cut=cut, move=move, moved=moved):
                moved.append(old)
                if cut == "rename" and len(moved) == 7:
                    raise KeyboardInterrupt
                return move(old, new)

            with self.subTest(cut), patch.object(upkeep.shutil, "move", rename):
                with self.assertRaises(KeyboardInterrupt):
                    start()
                marker = self.state / "restoring.json"
                self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
                self.assertEqual(self.installed, [])
                yield

    def test_netbox_waits_for_no_job_its_queue_lost_and_looks_at_every_switch_again(self):
        self.server.take(self.root, previous=self.one)
        self.upgrade()
        self.go("rollback")
        steps = [step for step, _, _ in self.server.composed]
        loaded = max(n for n, step in enumerate(steps) if "pg_restore" in step)
        said = [step for step in steps[loaded:] if step.startswith("psql netbox ")]
        self.assertIn("UPDATE core_job SET status = 'errored'", said[0])
        self.assertIn(
            "IF to_regclass('public.core_job') IS NOT NULL", said[0], "a server without NetBox"
        )
        self.assertIn("SET agreed = '', digest = '', differences = '[]'", said[1])

    def test_a_rollback_goes_on_after_it_was_cut_off(self):
        self.server.take(self.root, previous=self.one)
        self.upgrade()
        for _ in self.cuts(lambda: self.go("rollback"), self.CUTS):
            self.assertEqual(command.again(["rollback"]), "sh setup.sh rollback")
            self.assertEqual(
                [(self.root / name).read_text() for name in ("setup.sh", "tools/a.py")],
                ["two\n"] * 2,
                "until the end this version has to go on",
            )
            for word in ("install", "merged", "access", "onboard"):
                with self.assertRaisesRegex(Stopped, "Go on with: sh setup.sh rollback$"):
                    self.go(word)
            for word in ("upkeep", "sync"):
                self.assertEqual(self.go(word), 0, "a timer only says it")
            self.go("rollback")
            self.back()
            text = (self.state / "foundation/compose.env").read_text()
            self.assertIn("EDGE_LAN_ADDRESS=192.0.2.1\nEDGE_TAILNET_ADDRESS=192.0.2.2\n", text)

    def test_a_restore_on_an_empty_server_goes_on_without_asking_again(self):
        self.server.take(self.root)
        self.server.volumes = {}
        shutil.rmtree(self.root)
        self.version("two", self.root)
        shutil.rmtree(self.state / "foundation")
        (self.state / "installed").unlink()
        words = ("restore", str(self.backups))
        known = {"BACKUP_PASSWORD": Server.PASSWORD, "EDGE_LAN_ADDRESS": "198.51.100.7"}

        def start():
            with patch.dict(os.environ, known):
                self.go(*words)

        for _ in self.cuts(start, self.CUTS[1:]):  # there is no volume to remove
            self.assertEqual(command.again(list(words)), f"sh setup.sh restore {self.backups}")
            with self.assertRaisesRegex(Stopped, "restore is not finished"):
                self.go("rollback")
            with (
                patch.dict(os.environ, EDGE_LAN_ADDRESS="198.51.100.7"),
                patch.object(upkeep.getpass, "getpass", side_effect=AssertionError),
            ):
                self.go(*words)
            self.back()
            text = (self.state / "foundation/compose.env").read_text()
            self.assertIn("EDGE_LAN_ADDRESS=198.51.100.7\nEDGE_TAILNET_ADDRESS=\n", text)

    def test_what_can_fail_comes_before_anything_is_removed(self):
        self.server.take(self.root, previous=self.one)
        self.upgrade()
        volumes = dict(self.server.volumes)
        for unreadable, cut in (("/backup/files", ""), ("/backup/volumes", ""), ("", "pull")):
            self.server.unreadable, self.server.cut = unreadable, cut
            with (
                self.subTest(unreadable or cut),
                self.assertRaises(KeyboardInterrupt if cut else Stopped),
            ):
                self.go("rollback")
            self.assertEqual((self.server.volumes, self.seen()), (volumes, ["two"] * 4))
            self.assertEqual((upkeep.unfinished(), self.installed), ({}, []))
        self.server.unreadable = ""
        self.go("rollback")
        self.back()

    def test_a_rollback_waits_for_the_job_that_is_at_work_on_a_switch(self):
        self.server.take(self.root, previous=self.one)
        self.upgrade()
        volumes = dict(self.server.volumes)
        self.server.busy = 9  # it goes on for longer than the wait
        with self.assertRaisesRegex(
            Stopped, "at work on a switch for half an hour; nothing was removed"
        ):
            self.go("rollback")
        self.assertEqual((self.server.volumes, self.seen()), (volumes, ["two"] * 4))
        self.assertEqual((upkeep.unfinished(), self.installed), ({}, []))
        self.assertEqual(self.server.asked[-1], f"rm -f {self.PROJECT}-hold")
        self.server.busy = 3
        with patch.object(upkeep.time, "sleep"):
            self.go("rollback")
        self.back()
        asked = self.server.asked
        free = len(asked) - 1 - asked[::-1].index(f"logs {self.PROJECT}-hold")
        after = [row.split(" --")[0] for row in asked[free + 1 :]]
        self.assertEqual(after[:2], ["container ls -q -a", f"rm -f {self.PROJECT}-hold"])

    def test_after_the_last_step_of_a_rollback_the_installation_goes_on(self):
        self.server.take(self.root, previous=self.one)
        self.upgrade()
        with patch.object(command.subprocess, "call", side_effect=KeyboardInterrupt):
            said = self.go("rollback")
        self.assertEqual(self.seen(), ["one"] * 4)
        self.assertRegex(said, "To go on: sh setup.sh$")
        # Cut off while it tidies up: the same command ends it, without another rollback.
        discard = upkeep._discard

        def cut(path):
            if path.name == "replaced":
                raise KeyboardInterrupt
            discard(path)

        self.server.volumes, self.server.asked = dict.fromkeys(self.server.volumes, "migrated"), []
        with patch.object(upkeep, "_discard", cut), self.assertRaises(KeyboardInterrupt):
            self.go("rollback")
        self.assertEqual(command.again(["rollback"]), "sh setup.sh rollback")
        self.server.asked = []
        self.installed.clear()
        self.go("rollback")
        self.assertFalse([row for row in self.server.asked if row.startswith("volume")])
        self.back()

    def test_there_is_nothing_to_roll_back_on_an_empty_server(self):
        shutil.rmtree(self.state / "foundation")
        with self.assertRaisesRegex(Stopped, "Nothing is installed here.*sh setup.sh restore FOLDER"):
            self.go("rollback")

    def test_a_restore_never_replaces_what_is_there(self):
        self.server.take(self.root)
        words = ("restore", str(self.backups))
        write(self.root, {"mine": ""})
        with patch.object(
            upkeep.getpass, "getpass", side_effect=AssertionError
        ):  # it does not ask first
            with self.assertRaisesRegex(Stopped, "an installation here already"):
                self.go(*words)
            shutil.rmtree(self.state / "foundation")
            with self.assertRaisesRegex(Stopped, "has changes"):
                self.go(*words)
            (self.root / "mine").unlink()
            with self.assertRaisesRegex(Stopped, "is not a backup folder"):
                self.go("restore", str(self.root))
        with (
            patch.dict(os.environ, BACKUP_PASSWORD=Server.PASSWORD),
            self.assertRaisesRegex(
                Stopped, f"docker volume rm {self.PROJECT}_git {self.PROJECT}_media$"
            ),
        ):
            self.go(*words)
        self.server.volumes = {}
        with (
            patch.dict(os.environ, BACKUP_PASSWORD="wrong"),
            self.assertRaisesRegex(Stopped, "another password"),
        ):
            self.go(*words)
        self.assertEqual((self.server.volumes, upkeep.unfinished(), self.seen()), ({}, {}, ["one"] * 4))

    def test_a_rollback_shows_the_backups_and_takes_the_one_of_this_upgrade(self):
        self.server.take(self.root)
        with self.assertRaisesRegex(Stopped, "No pre-upgrade backup"):
            self.go("rollback")
        self.server.snapshots.clear()
        shutil.rmtree(self.backups / "files-1")
        first = self.server.take(self.root, previous=self.one)
        self.upgrade()
        second = self.server.take(self.root, previous=self.two)
        self.server.take(self.root)
        (self.root / "tools/a.py").write_text("edited\n")
        with self.assertRaisesRegex(Stopped, "Nothing was changed"):
            self.go("rollback", answer="no")
        said = self.said.getvalue()
        for name, day, commit in ((first, 1, self.one), (second, 2, self.two)):
            when = datetime.fromisoformat(f"2030-01-0{day}T12:00:00Z").astimezone()
            self.assertIn(f"{name[:12]}   {when:%Y-%m-%d %H:%M}   version {commit[:10]}", said)
        self.assertEqual(said.count("version "), 2, "no nightly backup")
        self.assertIn(f"version {self.two[:10]}   <- this one", said, "the newest")
        self.assertIn("not committed: tools/a.py", said)
        write(self.state, {"upgrade.json": json.dumps({"snapshot": first})})
        with self.assertRaisesRegex(Stopped, "Nothing was changed"):
            self.go("rollback", answer="")
        self.assertIn(f"version {self.one[:10]}   <- this one", self.said.getvalue())
        for answer, version in ((second[:12], "two"), ("yes", "one")):
            with self.subTest(answer), patch.object(upkeep, "restore") as restore:
                self.go("rollback", answer=answer)
                chosen = {"two": second, "one": first}[version]
                restore.assert_called_once_with(
                    str(self.backups), Server.PASSWORD, chosen, self.PROJECT
                )
        self.assertEqual(self.seen()[1], "edited")

    def test_a_rollback_from_the_middle_of_a_merge(self):
        self.server.take(self.root, previous=self.one)
        self.upgrade()
        git(self.root, "checkout", "-q", "-b", "side", self.one)
        write(self.root, {"tools/a.py": "side\n"})
        git(self.root, "commit", "-q", "-a", "-m", "side")
        git(self.root, "checkout", "-q", "main")
        with self.assertRaises(AssertionError):
            git(self.root, "merge", "side")
        self.assertIn("UU tools/a.py", git(self.root, "status", "--porcelain"))
        self.go("rollback")
        self.back()

    def test_the_files_go_back_to_the_commit_that_ran_before(self):
        """The backup may have been made when this folder or the platform's Git had the new version already."""
        drafts = dict.fromkeys(yours.DRAFTS, "answers: 1\n")
        write(self.root, {"inventory/site.yml": "merged\n"})
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "a setting that was not applied yet")
        merged = git(self.root, "rev-parse", "HEAD")
        git(self.root, "reset", "-q", "--hard", self.one)
        write(self.root, drafts)
        self.server.take(self.root, previous=merged)
        git(self.root, "reset", "-q", "--hard", self.one)
        self.upgrade()
        self.server.take(self.root, previous=self.one)  # as older versions did it
        write(self.root, {"new": "unpacked, not committed\n"})
        self.server.take(self.root, previous=self.two)
        for row, commit, changes in (
            (0, merged, " M inventory/onboarding.yml\n?? inventory/mappings/"),
            (1, self.one, ""),
            (2, self.two, ""),
        ):
            with self.subTest(row):
                self.go("rollback", answer=self.server.snapshots[row]["id"][:12])
                self.assertEqual(git(self.root, "rev-parse", "HEAD"), commit)
                self.assertEqual(git(self.root, "status", "--porcelain"), changes.strip())
                self.assertFalse((self.state / "previous").exists())
                words = [words for words, _, _ in self.server.composed if "update-ref" in words]
                self.assertRegex(
                    words[-1], f"network/blueprint.git update-ref refs/heads/main {commit}$"
                )
                if changes:
                    self.assertEqual((self.root / "inventory/site.yml").read_text(), "merged\n")
                    self.assertEqual((self.root / yours.SCOPE).read_text(), "answers: 1\n")

    def test_the_printed_command_goes_on_and_never_starts_over(self):
        for words, expected in (
            (["install"], "sh setup.sh"),
            (["fetch"], "RELEASE_URL=... sh setup.sh upgrade"),
            (["merged"], "sh setup.sh apply"),
            (["access"], "sh setup.sh access"),
            (["restore", "/mnt/a b"], "sh setup.sh restore '/mnt/a b'"),
            (["admin", "ana"], "sh automation/openbao.sh admin ana"),
        ):
            self.assertEqual(command.again(words), expected)
        for problem in (Waiting("nobody"), Stopped("no answer"), KeyboardInterrupt(), EOFError()):
            with patch.object(command, "main", side_effect=problem):
                self.assertRegex(command.run(["merged"]), ": sh setup.sh apply$")


FIXTURE = {"project": "netops-poc-" + "0" * 16, "snapshot": "a" * 64, "origin": "b" * 64}


def exchange(test):
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    folder = Path(temp.name) / "recovery"
    for path in (folder, folder / "repository", folder / "escrow"):
        path.mkdir(mode=0o700)
    for name, text in (
        ("escrow/password", "synthetic"),
        ("escrow/login", "synthetic"),
        ("fixture.json", json.dumps(FIXTURE)),
    ):
        (folder / name).write_text(text)
        (folder / name).chmod(0o600)
    return folder


@unittest.skipUnless(sys.platform == "linux", "needs Linux file modes and links")
class Exchange(unittest.TestCase):
    def test_protected_exchange_is_read(self):
        self.assertEqual(read_fixture(exchange(self)), FIXTURE)

    def test_anything_else_is_refused(self):
        def linked(folder):
            (folder / "escrow/password").rename(folder.parent / "elsewhere")
            (folder / "escrow/password").symlink_to(folder.parent / "elsewhere")

        def described(**changes):
            return lambda folder: (folder / "fixture.json").write_text(json.dumps(FIXTURE | changes))

        cases = {
            "source tree came along": lambda folder: (folder / "tools").mkdir(),
            "more in escrow": lambda folder: (folder / "escrow/compose.env").touch(),
            "escrow readable by others": lambda folder: (folder / "escrow/password").chmod(0o644),
            "escrow is a link": linked,
            "interrupted source": lambda folder: (folder / "fixture.json").unlink(),
            "more metadata": described(password="synthetic"),
            "short snapshot": described(snapshot="abcd1234"),
            "foreign project": described(project="netops"),
        }
        for case, damage in cases.items():
            with self.subTest(case):
                folder = exchange(self)
                damage(folder)
                with self.assertRaises(SystemExit):
                    read_fixture(folder)


class Guests(unittest.TestCase):
    def refused(self, phase, folder, message):
        with (
            patch.object(sys, "argv", ["release_recovery", phase]),
            patch.object(release_recovery, "EXCHANGE", folder),
            patch.object(release_recovery, "_empty_guest"),
            patch.object(release_recovery, "phase") as work,
            self.assertRaisesRegex(SystemExit, message),
        ):
            release_recovery.main()
        work.assert_not_called()

    def test_a_used_guest_cannot_be_the_source(self):
        with tempfile.TemporaryDirectory() as folder:
            self.refused("origin", Path(folder), "fresh guest")

    def test_the_source_cannot_be_its_own_spare(self):
        with (
            patch.object(release_recovery, "read_fixture", return_value=FIXTURE),
            patch.object(release_recovery, "guest_id", return_value=FIXTURE["origin"]),
        ):
            self.refused("spare", Path("unused"), "must not be the guest")


class Isolation(unittest.TestCase):
    def test_exposed_foreign_or_missing_services_are_refused(self):
        project = FIXTURE["project"]
        store = f"{project}\topenbao\trunning\t8200/tcp\n"
        database = f"{project}\tpostgres\trunning\t5432/tcp\n"
        isolated(store + database, project)
        for case, rows in {
            "published port": store + database.replace("5432/tcp", "0.0.0.0:5432->5432/tcp"),
            "another container": store + database + "\t\trunning\t\n",
            "another project": store + database.replace(project, "netops"),
            "stopped store": store.replace("running", "restarting") + database,
            "no database": store,
        }.items():
            with self.subTest(case), self.assertRaises(SystemExit):
                isolated(rows, project)


if __name__ == "__main__":
    unittest.main()
