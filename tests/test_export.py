"""One-way handover through real, isolated Git repositories and a single bundle."""

import base64
import gzip
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(folder, *args):
    return subprocess.check_output(["git", *args], cwd=folder, text=True).strip()


@unittest.skipUnless(os.name == "posix", "the export runs on a Linux build host")
class Export(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.bundle = self.root / "one transfer.bundle"
        self.source.mkdir()
        git(self.source, "init", "-q", "-b", "main")
        git(self.source, "config", "user.name", "Original developer")
        git(self.source, "config", "user.email", "developer@example.org")
        git(self.source, "remote", "add", "origin", "https://source.invalid/dev")
        (self.source / "automation").mkdir()
        for script in ("export.sh", "release-tree.sh"):
            shutil.copyfile(ROOT / "automation" / script, self.source / "automation" / script)
        self.write("VERSION", "1.0\n")
        self.write(".gitignore", "state/\n")
        self.write("state/private-words", "private-canary\n")
        self.write("setup.sh", "private-canary: historical only")
        self.commit()
        self.history = git(self.source, "rev-parse", "HEAD:setup.sh")
        self.write("setup.sh", "echo ready\n")
        self.write("packages/inventory/model.py", "# shipped\n")
        self.write("examples/cameras.yml", "recorders: {}\n")
        self.write("standards/contexts/global.yml", "defaults: {}\n")
        self.write("lab/devices/inventory.yml", "simulated: true\n")
        for name in (
            "inventory/cameras.yml",
            "inventory/diagnostics.yml",
            "inventory/new/source.yml",
            "changes/CHG.yml",
            "lab/generated/output",
            "automation/access.yml",
            "standards/contexts/site-one.yml",
            "standards/contexts/role-access.yml",
            "standards/contexts/model-one.yml",
        ):
            self.write(name, "private-canary: installation only\n")
        self.commit()

    def write(self, name, data):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)

    def commit(self):
        git(self.source, "add", "-A")
        git(self.source, "commit", "-qm", "private-canary: old history")

    def export(self, destination=None):
        return subprocess.run(
            ["sh", "automation/export.sh", destination or self.bundle],
            cwd=self.source,
            text=True,
            capture_output=True,
            env=os.environ | {"GIT_AUTHOR_NAME": "Original developer", "LC_ALL": "C"},
        )

    def assert_refused(self, result, *secrets):
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.bundle.exists())
        for secret in ("private-canary", *secrets):
            self.assertNotIn(secret.lower(), (result.stdout + result.stderr).lower())

    def test_new_work_repository_without_development_objects(self):
        result = self.export()
        self.assertEqual(result.returncode, 0, result.stderr)
        work = self.root / "work"
        git(self.root, "clone", "-q", "--branch", "main", str(self.bundle), str(work))
        self.assertIn(git(work, "rev-parse", "HEAD"), result.stdout)
        self.assertIn(git(self.source, "rev-parse", "HEAD"), result.stdout)
        self.assertEqual(git(work, "rev-list", "--all", "--count"), "1")
        self.assertEqual(git(work, "log", "-1", "--format=%an"), "NetOps")
        self.assertEqual(git(work, "remote", "get-url", "origin"), str(self.bundle))
        self.assertEqual(
            set(git(work, "ls-files").splitlines()),
            {
                "VERSION",
                ".gitignore",
                "automation/export.sh",
                "automation/release-tree.sh",
                "setup.sh",
                "packages/inventory/model.py",
                "examples/cameras.yml",
                "lab/devices/inventory.yml",
                "standards/contexts/global.yml",
            },
        )
        objects = git(
            work, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
        ).splitlines()
        self.assertNotIn(self.history, objects)
        self.assertNotIn(git(self.source, "rev-parse", "HEAD:inventory/cameras.yml"), objects)
        self.assertEqual(self.bundle.stat().st_mode & 0o077, 0)

    def test_never_overwrite_or_export_inside_checkout(self):
        self.bundle.write_bytes(b"existing handover")
        self.assertNotEqual(self.export().returncode, 0)
        self.assertEqual(self.bundle.read_bytes(), b"existing handover")
        self.assertNotEqual(self.export(self.source / "local.bundle").returncode, 0)
        self.assertFalse((self.source / "local.bundle").exists())

    def test_unresolved_links_or_submodules_stop_standalone_release(self):
        link = self.source / "elsewhere"
        link.symlink_to("../private-canary")
        self.commit()
        self.assertNotEqual(self.export().returncode, 0)
        self.assertFalse(self.bundle.exists())
        link.unlink()
        git(self.source, "add", "-A")
        git(
            self.source,
            "update-index",
            "--add",
            "--cacheinfo",
            "160000",
            git(self.source, "rev-parse", "HEAD"),
            "external",
        )
        git(self.source, "commit", "-qm", "Reference outside the tree")
        self.assertNotEqual(self.export().returncode, 0)
        self.assertFalse(self.bundle.exists())

    def test_packages_images_and_ignored_source_do_not_cross_the_boundary(self):
        for name in (
            "plugins/branching.whl",
            "images/switch.SWI",
            "runner.tar.gz",
            "copy.bundle",
            "ignored",
            "odd\nname",
        ):
            with self.subTest(name=name):
                self.write(".gitignore", "state/\nignored\n")
                self.write(name, "not source")
                git(self.source, "add", "-f", name)
                self.commit()
                result = self.export()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.bundle.exists())
                (self.source / name).unlink()

    def test_catalogue_must_be_attributed_readable_and_clean_after_decompression(self):
        self.write("catalog/UPSTREAM", "https://example.invalid/catalogue\n" + "1" * 40)
        folder = self.source / "catalog/library"
        folder.mkdir()
        path = folder / "test.jsonl.gz"
        clean = gzip.compress(b'{"model":"synthetic"}\n', mtime=0)
        path.write_bytes(clean)
        self.commit()
        self.assertNotEqual(self.export().returncode, 0)
        self.write("catalog/LICENSE.txt", "Synthetic test catalogue")
        for data in (
            b"not gzip",
            gzip.compress(b'{"model":"private-canary"}'),
            gzip.compress(b"ghp_" + b"A" * 32),
        ):
            with self.subTest(size=len(data)):
                path.write_bytes(data)
                self.commit()
                result = self.export()
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("private-canary", result.stderr)
                self.assertNotIn("A" * 32, result.stderr)
                self.assertFalse(self.bundle.exists())
        path.write_bytes(clean)
        self.commit()
        result = self.export()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_partial_output_or_sensitive_diagnostics_on_failed_scan(self):
        for name, text, words in (
            ("notes", "a PRIVATE-canary\n", "private-canary"),
            ("private-canary.txt", "test", "private-canary"),
            ("ghp_" + "A" * 32, "test", "private-canary"),
            ("notes", "binary\x00" + "ghp_" + "A" * 32, "private-canary"),
            ("notes", "s." + "A" * 24, "private-canary"),
            ("notes", "hvb." + "A" * 32, "private-canary"),
            ("notes", "no match", "["),
            ("notes", "blank line", "private-canary\n"),
        ):
            with self.subTest(name=name, words=words):
                self.write(name, text)
                self.write("state/private-words", words + "\n")
                self.commit()
                result = self.export()
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("private-canary", (result.stdout + result.stderr).lower())
                self.assertNotIn("A" * 32, result.stdout + result.stderr)
                self.assertEqual(list(self.root.iterdir()), [self.source])
                (self.source / name).unlink()

    def test_private_word_file_cannot_silently_stop_matching(self):
        self.write("notes", "private-canary\n")
        self.commit()
        for words in (
            b"private-canary\r\n",
            b"\xef\xbb\xbfprivate-canary\n",
            "private-canary\n".encode("utf-16"),
            b"private-canary \n",
            b"private-canary\t\n",
            b"private-canary\xe9\n",
        ):
            with self.subTest(words=words):
                self.write("state/private-words", words)
                self.assert_refused(self.export())

    def test_private_words_match_regardless_of_case_beyond_ascii(self):
        self.write("state/private-words", "z\u00fcrich-office\n")
        self.write("notes", "Z\u00dcRICH-OFFICE\n")
        self.commit()
        self.assert_refused(self.export())

    def test_content_the_scans_cannot_read_is_refused_under_any_name(self):
        packed = gzip.compress(b"private-canary", mtime=0)
        for name, data in (
            ("notes", packed),
            ("logo.svg", b"<svg>\x00</svg>"),
            ("notes.md", b"caf\xe9\n"),
            ("notes", base64.b64encode(packed)),
            ("notes", base64.b64encode(bytes(range(256)))),
            ("page.html", "<img src='data:image/png;base" + "64,AAAA'>\n"),
            ("group_vars.yml", "password: !vault |\n  $ANSIBLE_VAULT;1.1;AES256\n  6162\n"),
            ("notes", "-----BEGIN PGP " + "MESSAGE-----\nhQEM\n"),
        ):
            with self.subTest(name=name, size=len(data)):
                self.write(name, data)
                self.commit()
                self.assert_refused(self.export())
                (self.source / name).unlink()

    def test_hidden_credentials_are_refused_without_disclosure(self):
        secret = "synthetic-credential-canary"
        for name, text in (
            ("settings.yml", "url: https://svc:" + secret + "@git.corp-internal.net/repo\n"),
            (".netrc", "machine work.example login svc password " + secret + "\n"),
            (".docker/config.json", "{}\n"),
            ("deploy/id_ed25519", secret),
            ("headers", "Authorization: " + "Basic " + "c3ludGhldGljOnNlY3JldA==\n"),
            ("notes", "-----BEGIN PGP PRIVATE KEY " + "BLOCK-----\n"),
            ("notes", "AKIA" + "Q" * 16),
        ):
            with self.subTest(name=name):
                self.write(name, text)
                self.commit()
                self.assert_refused(self.export(), secret, "Q" * 16)
                (self.source / name).unlink()

    def test_placeholders_and_example_logins_are_released_unchanged(self):
        self.write(
            "notes/examples.md",
            "postgres://svc:${DB_PASSWORD:?}@db/app\n"
            "postgres://svc:%s@db/app\n"
            "https://user:pw@nd.example.org\n"
            "https://:password@127.0.0.1\n"
            "Gr\u00fc\u00dfe\n",
        )
        self.commit()
        result = self.export()
        self.assertEqual(result.returncode, 0, result.stderr)
        work = self.root / "work"
        git(self.root, "clone", "-q", "--branch", "main", str(self.bundle), str(work))
        self.assertEqual(
            git(work, "rev-parse", "HEAD:notes/examples.md"),
            git(self.source, "rev-parse", "HEAD:notes/examples.md"),
        )

    def test_no_address_in_this_repository_holds_a_password_the_export_refuses(self):
        script = (ROOT / "automation/export.sh").read_text(encoding="utf-8").splitlines()
        patterns = "\n".join(row for row in script if row.startswith(("login=", "placeholder=")))
        found = subprocess.run(
            [
                "sh",
                "-c",
                patterns + '\ngit grep --untracked -I -h -o -E -e "$login" | grep -vE "$placeholder"',
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )
        self.assertEqual(found.stdout, "", "use a placeholder or a host below example.com")
        self.assertEqual(found.returncode, 1, found.stderr)

    def test_catalogue_cannot_carry_data_outside_its_records(self):
        self.write("catalog/UPSTREAM", "https://example.invalid/catalogue\n" + "1" * 40)
        self.write("catalog/LICENSE.txt", "Synthetic test catalogue")
        record = b'{"model":"synthetic"}\n'
        named = io.BytesIO()
        with gzip.GzipFile(filename="hidden", mode="wb", fileobj=named, mtime=0) as stream:
            stream.write(record)
        for data in (
            named.getvalue(),
            gzip.compress(record, mtime=0) * 2,
            gzip.compress(b"\x00" + record, mtime=0),
        ):
            with self.subTest(size=len(data)):
                self.write("catalog/library/test.jsonl.gz", data)
                self.commit()
                self.assert_refused(self.export())

    def test_export_attributes_cannot_rewrite_released_files(self):
        self.write(".gitattributes", "version.txt export-subst\n")
        self.write("version.txt", "$Format:%an %ae$\n")
        self.commit()
        self.assert_refused(self.export(), "developer@example.org")

    def test_dirty_checkout_and_missing_private_patterns_stop_export(self):
        self.write("unreviewed", "not committed")
        self.assertNotEqual(self.export().returncode, 0)
        (self.source / "unreviewed").unlink()
        (self.source / "state/private-words").unlink()
        self.assertNotEqual(self.export().returncode, 0)
        self.assertFalse(self.bundle.exists())
