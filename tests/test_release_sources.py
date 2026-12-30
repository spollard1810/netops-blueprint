"""The reviewed collection source and validate.sh, without leaving this host."""

import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from lab.https import server
from lab.release_sources import mirror, proxy, retained_set

ROOT = Path(__file__).resolve().parents[1]


def tool(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


class Checkout(unittest.TestCase):
    """A scratch checkout holding one shipped script, with its own tools first on PATH."""

    script = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "automation").mkdir()
        shutil.copyfile(ROOT / "automation" / self.script, self.root / "automation" / self.script)

    def sh(self, *args, **env):
        path = f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}"
        return subprocess.run(
            ["sh", f"automation/{self.script}", *args],
            cwd=self.root,
            env={"PATH": path, "HOME": str(self.root), "LC_ALL": "C.UTF-8", **env},
            capture_output=True,
            text=True,
            timeout=120,
        )


@unittest.skipUnless(
    os.name == "posix" and all(map(shutil.which, ("ansible-galaxy", "curl", "openssl"))),
    "needs a POSIX host with curl, openssl and the locked ansible-core",
)
class ReviewedSource(Checkout):
    """The real clients against a retained set served over HTTPS."""

    script = "galaxy.sh"

    def setUp(self):
        super().setUp()
        tool(self.root / "bin" / "sleep", "exit 0")
        archives = self.root / "retained"
        for name, dependencies in (("base", "{}"), ("demo", "{acme.base: 1.0.0}")):
            source = self.root / "source" / name
            source.mkdir(parents=True)
            (source / "README.md").write_text("Synthetic.\n")
            (source / "notes.txt").write_text("Notes.\n")
            (source / "linked.txt").symlink_to("notes.txt")
            (source / "galaxy.yml").write_text(
                f"namespace: acme\nname: {name}\nversion: 1.0.0\nreadme: README.md\nauthors: [lab]\n"
                f"dependencies: {dependencies}\n"
            )
            subprocess.run(
                ["ansible-galaxy", "collection", "build", str(source), "--output-path", str(archives)],
                env={"PATH": os.environ["PATH"], "HOME": str(self.root), "LC_ALL": "C.UTF-8"},
                check=True,
                capture_output=True,
                timeout=60,
            )
        self.retained = retained_set(archives)
        self.review(self.retained)
        self.handler = mirror(self.retained)

    def review(self, names):
        """The list of collections, each with the checksum that the script itself prints for its archive."""
        listed = self.root / "automation" / "collections.yml"
        self.source("https://127.0.0.1:1")
        lines = ["collections:"]
        for name in names:
            folder = self.root / f"seen-{name}"
            if not folder.exists():
                command = [
                    "ansible-galaxy",
                    "collection",
                    "install",
                    "--offline",
                    "--no-deps",
                    "-p",
                    str(folder),
                ]
                env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "LC_ALL": "C.UTF-8"}
                env["ANSIBLE_COLLECTIONS_PATH"] = str(folder)
                archive = str(self.retained[name]["archive"])
                subprocess.run(
                    [*command, archive], env=env, check=True, capture_output=True, timeout=60
                )
            listed.write_text(f"collections:\n  - {{name: {name}, version: 1.0.0, files: none}}\n")
            files = re.search(f"{name}, files: ([a-f0-9]{{64}})", self.sh("install", folder).stderr)[1]
            tag = f"acme/{name.split('.')[1]}@v"
            lines.append(f"  - {{name: {name}, version: 1.0.0, files: {files}, tag: {tag}}}")
        (self.root / "automation" / "collections.yml").write_text("\n".join(lines) + "\n")

    def source(self, url):
        (self.root / "automation" / "galaxy.url").write_text(url + "/\n")

    def installed(self):
        return sorted(path.parent.name for path in (self.root / "installed").rglob("MANIFEST.json"))

    def test_only_a_trusted_certificate_opens_the_source(self):
        with server(self.handler) as (url, certificate), server(self.handler) as (_, other):
            self.source(url)
            for trust in ({}, {"SSL_CERT_FILE": other}):
                done = self.sh("check", **trust)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn('"classification":"certificate_untrusted"', done.stderr)
                self.assertNotEqual(self.sh("install", "installed", **trust).returncode, 0)
            self.assertEqual(self.installed(), [])
            trust = {"SSL_CERT_FILE": certificate}
            for args in (("check",), ("install", "installed")):
                done = self.sh(*args, **trust)
                self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(self.installed(), ["base", "demo"])

    def test_only_what_was_reviewed_is_installed_whatever_the_source_vouches_for(self):
        listed = self.root / "automation" / "collections.yml"
        reviewed = listed.read_text()
        base = reviewed.split("acme.base, version: 1.0.0, files: ")[1][:64]
        with server(self.handler) as (url, certificate):
            self.review(["acme.demo"])
            self.source(url)
            for text, why in (
                (listed.read_text(), "one that came along with another"),
                (reviewed.replace(base, "0" * 64), "the same version with other files"),
                (reviewed.replace(f", files: {base}", ""), "one without a checksum"),
            ):
                listed.write_text(text)
                done = self.sh("install", "installed", SSL_CERT_FILE=certificate)
                self.assertEqual(done.returncode, 1, why)
                self.assertIn(f"acme.base, files: {base}", done.stderr, why)
                self.assertIn('"classification":"content_differs"', done.stderr, why)
            listed.write_text(reviewed)
            done = self.sh("install", "installed", SSL_CERT_FILE=certificate)
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_outage_is_reported_by_kind_and_status(self):
        self.handler.down = True
        with server(self.handler) as (url, certificate):
            self.source(url)
            done = self.sh("check", SSL_CERT_FILE=certificate)
        self.assertEqual(done.returncode, 1, done.stderr)
        report = 'GALAXY SOURCE BLOCKED {"classification":"http_error","http_status":503}'
        self.assertIn(report, done.stderr)

    def tag(self, name, change=lambda folder: None):
        """The author's repository at acme/NAME on "github.com", with the release tag on what `change` left."""
        folder = self.root / "github" / "acme" / name
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(self.root / "source" / name, folder, symlinks=True)
        change(folder)
        who = ("-c", "user.name=lab", "-c", "user.email=lab@example.com")
        for args in (
            ("init", "-q"),
            ("add", "-A"),
            (*who, "commit", "-qm", "Release"),
            ("tag", "v1.0.0"),
        ):
            subprocess.run(
                ["git", *args], cwd=folder, env={"PATH": os.environ["PATH"]}, check=True, timeout=60
            )

    def github(self):
        (self.root / ".gitconfig").write_text(
            f'[url "file://{self.root}/github/"]\n\tinsteadOf = https://github.com/\n'
        )

    def test_every_way_galaxy_can_be_down_leads_to_the_release_tags(self):
        self.github()
        for name in ("base", "demo"):
            self.tag(name)
        # The real client repeats some of these by itself: here without its pauses, and with a short wait for an answer.
        (self.root / "quick").mkdir()
        (self.root / "quick/sitecustomize.py").write_text(
            "import time\ntime.sleep = lambda seconds: None\n"
        )
        script = self.root / "automation/galaxy.sh"
        shipped = script.read_text()

        class Down(self.handler):
            how = None

            def do_GET(self):
                if isinstance(self.how, int):
                    self.send_error(self.how)
                elif self.how == "hangs":
                    time.sleep(2)
                elif self.how == "breaks off":
                    self.send_response(200)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"{")

        with server(Down) as (url, certificate):
            self.source(url)
            text = shipped.replace("shipped=https://galaxy.ansible.com/", f"shipped={url}/")
            script.write_text(text.replace("--timeout=15", "--timeout=1"))
            env = {"SSL_CERT_FILE": certificate, "PYTHONPATH": str(self.root / "quick")}
            for how in (429, 500, 502, 503, 520, "hangs", "closes", "breaks off", 403):
                with self.subTest(how=how):
                    Down.how = how
                    done = self.sh("install", "installed", **env)
                    self.assertEqual(done.returncode == 0, how != 403, done.stderr)
                    self.assertEqual("release tags on github.com" in done.stdout, how != 403)
                    self.assertEqual(self.installed(), [] if how == 403 else ["base", "demo"])
                    shutil.rmtree(self.root / "installed", ignore_errors=True)

    def test_collections_that_were_used_pass_again_without_what_python_compiled(self):
        with server(self.handler) as (url, certificate):
            self.source(url)
            for _ in range(2):
                done = self.sh("install", "installed", SSL_CERT_FILE=certificate)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(list((self.root / "installed").rglob("*.pyc")), [])
                compiled = self.root / "installed/ansible_collections/acme/demo/plugins/__pycache__"
                compiled.mkdir(parents=True)
                (compiled / "demo.cpython-312.pyc").write_text("compiled")

    def test_without_galaxy_the_release_tags_do_when_they_hold_what_was_reviewed(self):
        shutil.copyfile(self.root / "source/demo/README.md", self.root / "elsewhere")
        self.github()
        self.source("https://galaxy.ansible.com")
        self.tag("base")

        def link(target):
            def change(folder):
                (folder / "README.md").rename(folder / "about.md")
                (folder / "README.md").symlink_to(target)
                (folder / "galaxy.yml").write_text(
                    (folder / "galaxy.yml").read_text() + "build_ignore: [about.md]\n"
                )

            return change

        with proxy("127.0.0.1") as web:
            web.refuse = ("",)
            # A Git hook sets these; the checkout they name must not be touched.
            env = {"https_proxy": web.url, "GIT_DIR": str(self.root / "own"), "GIT_INDEX_FILE": "own"}
            for why, change in (
                ("a changed byte", lambda folder: (folder / "README.md").write_text("synthetic.\n")),
                ("an extra file", lambda folder: (folder / "more.py").write_text("")),
                ("an extra link to a folder", lambda folder: (folder / "more").symlink_to(".")),
                ("a missing file", lambda folder: (folder / "notes.txt").unlink()),
                ("a link that leaves it, to the same text", link(self.root / "elsewhere")),
                ("a link to nothing", lambda folder: (folder / "more").symlink_to("nothing")),
                (
                    "another collection",
                    lambda folder: shutil.copy(self.root / "source/base/galaxy.yml", folder),
                ),
            ):
                with self.subTest(why):
                    self.tag("demo", change)
                    done = self.sh("install", "refused", **env)
                    self.assertEqual(done.returncode, 1)
                    self.assertIn("GALAXY SOURCE BLOCKED", done.stderr)
                    shutil.rmtree(self.root / "refused", ignore_errors=True)
            with self.subTest("no such tag"):
                self.tag("demo")
                demo = self.root / "github/acme/demo"
                subprocess.run(
                    ["git", "tag", "-d", "v1.0.0"], cwd=demo, check=True, capture_output=True
                )
                done = self.sh("install", "refused", **env)
                self.assertIn('"classification":"install_failed"', done.stderr)
            self.tag("demo")
            for args in (("install", "installed"), ("download", "retained-tags")):
                done = self.sh(*args, **env)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(len(done.stdout.splitlines()), 1, done.stdout)
                self.assertIn("release tags on github.com", done.stdout)
            self.assertEqual(self.installed(), ["base", "demo"])
            self.assertEqual(
                sorted(retained_set(self.root / "retained-tags")), ["acme.base", "acme.demo"]
            )
            self.assertFalse((self.root / "own").exists())
            self.assertEqual(set(web.hosts), {"galaxy.ansible.com"})

    def test_the_web_proxy_is_used_and_never_bypassed(self):
        with server(self.handler) as (url, certificate), proxy("127.0.0.1") as web:
            self.source(url)
            env = {"https_proxy": web.url, "SSL_CERT_FILE": certificate}
            done = self.sh("install", "installed", **env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("127.0.0.1", web.hosts)
            web.refuse = ("127.0.0.1",)
            self.assertNotEqual(self.sh("check", **env).returncode, 0)


@unittest.skipUnless(os.name == "posix", "runs the shell script")
class Validation(Checkout):
    script = "validate.sh"

    def test_a_check_that_did_not_run_is_not_reported_as_passed(self):
        tool(self.root / "bin" / "docker", "exit 1")
        done = self.sh("infra")
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("validate: ok", done.stdout)
        self.assertIn("tofu compose syslog", done.stderr)

    def test_checks_use_the_locked_tools_without_an_activation_script(self):
        tool(self.root / "bin" / "uv", "exit 0")
        tool(self.root / ".venv" / "bin" / "ruff", 'echo "$1" >> calls')
        done = self.sh("ruff")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.root / "calls").read_text().split(), ["check", "format"])
