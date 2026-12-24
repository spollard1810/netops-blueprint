"""The settings repository: real Git repositories in a temporary folder, a stand-in for the web part of Gitea or GitHub."""

import base64
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from netops import Refused, branches
from tools.setup import services, yours
from tools.setup.services import Stopped


def git(folder, *args, **kwargs):
    who = ("-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "core.autocrlf=false")
    done = subprocess.run(
        ["git", "-C", str(folder), *who, *args], capture_output=True, text=True, **kwargs
    )
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout.strip()


class Host(yours.Gitea):
    """Where the settings live, without its web API."""

    def __init__(self, folder):
        self.remote, self.login, self.repository = str(folder), "", "network/settings"
        self.open, self.told = {}, []

    def pulls(self):
        return [(n, branch, git(self.remote, "rev-parse", branch)) for n, branch in self.open.items()]

    def propose(self, branch, title):
        self.open[len(self.open) + 1] = branch
        return len(self.open)

    def tell(self, commit, state, text):
        self.told.append((state, text))

    def merge(self, number):
        git(self.remote, "update-ref", "refs/heads/main", self.open.pop(number))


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
        self.host, self.state = Host(self.own), "success"
        for target, name, value in (
            (yours, "LOCAL", self.root / "local.git"),
            (yours, "NOTES", self.root / "notes.json"),
            (yours, "home", lambda: self.host),
            (services, "GITEA_REPO", str(self.code)),
            (services, "stored", lambda name: ""),
            (yours, "stored", lambda name: ""),
            (services, "_who", lambda: "By somebody"),
            (services, "check_state", lambda commit, event="pull_request": self.state),
            (services, "checked", lambda branch, *rest: branch),
            (services, "finish", self.finish),
            (services, "merge", lambda branch, *rest: self.finish(branch)),
        ):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)

    def finish(self, branch, *rest):
        git(self.code, "update-ref", "refs/heads/main", branch)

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
        self.assertEqual(
            yours.overridden(["standards/contexts/global.yml", "tools/a.py"]),
            ["standards/contexts/global.yml"],
        )

    def test_a_file_taken_back_is_the_shipped_one_again_and_an_own_one_goes(self):
        self.start()
        shipped = git(self.code, "rev-list", "--max-parents=0", "main")
        yours.git("fetch", "-q", str(self.code), "+refs/heads/main:refs/tmp")
        yours.git("update-ref", "refs/code/shipped", shipped)
        self.commit(self.own, {"inventory/own.yml": "a\n"}, "one more")
        yours.sync()
        self.assertEqual(self.file("inventory/own.yml"), "a")
        self.commit(self.own, {}, "back", remove=["inventory/own.yml", "standards/contexts/global.yml"])
        yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: shipped")
        with self.assertRaises(AssertionError):
            self.file("inventory/own.yml")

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
        self.host.merge(1)
        yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: better")
        self.assertNotIn("settings/ntp", git(self.code, "branch", "--list"), "its branch is gone")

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
                {"number": n, "head": {"ref": b, "sha": self.git("rev-parse", b)}}
                for n, b in self.pulls.items()
            ]
        if (method, path) == ("POST", "/pulls"):
            number = len(self.pulls) + 1
            self.pulls[number] = body["head"]
            return 201, {
                "number": number,
                "html_url": f"https://github.com/acme/netops-settings/pull/{number}",
            }
        if method == "PUT" and path.startswith("/pulls/"):
            number = int(path.split("/")[2])
            head = self.git("rev-parse", self.pulls[number])
            if ("success", head) not in self.statuses:
                return 405, {"message": "Required status check is expected"}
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
        return 200, {}


class OnGitHub(Settings):
    """Everything above once more, with the settings on GitHub."""

    def setUp(self):
        super().setUp()
        self.github = Github(self.own)
        self.addCleanup(self.github.server.shutdown)
        self.host = yours.GitHub("https://github.com/acme/netops-settings", "gh-token")
        self.host.remote = str(self.own)
        self.host.http = services.Http(self.github.api, "Bearer gh-token", "GitHub")
        self.host.usable()
        self.host.open, self.host.told, tell = self.github.pulls, [], self.host.tell

        def told(commit, state, text):
            self.host.told.append((state, text))
            tell(commit, state, text)

        self.host.tell = told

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
        self.assertEqual((number, link), (1, "https://github.com/acme/netops-settings/pull/1"))
        self.state = "pending"
        yours.sync()
        self.state = "success"
        yours.sync()
        self.host.merge(1)
        yours.sync()
        self.assertEqual(self.file("standards/contexts/global.yml"), "ntp: form")
        self.assertEqual(self.file("standards/configlets/ios/new.j2"), "x")


class GitHub(unittest.TestCase):
    def test_only_a_private_repository_the_token_may_write_to(self):
        host = yours.GitHub("https://github.com/acme/netops-settings.git", "t")
        self.assertEqual(
            (host.api, host.repository), ("https://api.github.com", "acme/netops-settings")
        )
        self.assertEqual(
            yours.GitHub("https://git.acme.org/a/b", "t").api, "https://git.acme.org/api/v3"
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
        for wrong in ("http://github.com/a/b", "https://github.com/a", "git@github.com:a/b.git"):
            with self.subTest(wrong), self.assertRaisesRegex(Stopped, "address like"):
                yours.GitHub(wrong, "t")


if __name__ == "__main__":
    unittest.main()
