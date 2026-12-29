"""The reviewed collection source and validate.sh, without leaving this host."""

import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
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
        """The list of collections, each with the checksum of what its archive holds."""
        lines = ["collections:"]
        for name in names:
            with tarfile.open(self.retained[name]["archive"]) as archive:
                files = hashlib.sha256(archive.extractfile("FILES.json").read()).hexdigest()
            lines.append(f"  - {{name: {name}, version: 1.0.0, files: {files}}}")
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
            self.source(url)
            self.review(["acme.demo"])
            for text, why in (
                (listed.read_text(), "one that came along with another"),
                (reviewed.replace(base, "0" * 64), "the same version with other files"),
                (reviewed.replace(f", files: {base}", ""), "one without a checksum"),
            ):
                listed.write_text(text)
                done = self.sh("install", "installed", SSL_CERT_FILE=certificate)
                self.assertEqual(done.returncode, 1, why)
                self.assertIn(f"{base}  acme/base/FILES.json", done.stderr, why)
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
