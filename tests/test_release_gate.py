"""A partial, stale or mixed set of results is not acceptance."""

import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from lab import release_gate as gate
from lab.release_evidence import publish

ROOT = Path(__file__).parents[1]


class Gate(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "results"
        self.root.mkdir()
        self.candidate = {"commit": "1" * 40, "tree": "2" * 40}
        self.basis = {
            "source": {"commit": "9" * 40, "tree": "2" * 40, "archive_sha256": "8" * 64},
            "image": {"file": "ubuntu.img", "release": "release-20261213", "sha256": "7" * 64},
            "judge": {"lab/release_gate.py": "6" * 64},
        }

    def verdict(self):
        return gate.verdict(self.root, self.candidate, self.basis)

    def store(self, name, obs, **more):
        row = {
            "candidate": self.candidate,
            "gate": name,
            "status": "passed",
            "elapsed_seconds": 1.0,
            "exit": 0,
            "observations": obs,
            "environment": {
                "image": "20261213",
                "kernel": "6.8.0",
                "packages": {"docker.io": "29.1.3"},
            },
        }
        (self.root / (name + ".json")).write_text(json.dumps(row | more))

    def test_both_test_runs_count_and_neither_may_fail(self):
        first, second = "Ran 5 tests in 0.2s\n\nOK\n", "Ran 3 tests in 0.1s\n\n"
        report = first + second + "OK\nvalidate: ok\n"
        self.assertEqual(gate.check_output("unit", report.encode())["tests"], 8)
        with self.assertRaises(ValueError):
            gate.check_output("unit", report.replace(second + "OK", second + "FAILED").encode())

    def test_missing_or_wrong_gate_is_never_a_pass(self):
        self.store("browser", {}, gate="unit")
        self.store("lock", None, status="not_run")
        report = self.verdict()
        self.assertEqual((report["status"], report["failed"]), ("failed", ["browser"]))
        self.assertEqual(set(report["not_run"]), set(gate.GATES) - {"browser"})
        self.assertEqual({p["status"] for p in report["p0"].values()}, {"failed", "not_run"})
        (self.root / "browser.json").unlink()
        self.assertEqual(
            (self.verdict()["status"], self.verdict()["failed"]), ("failed", []), "not run is no pass"
        )

    def test_exit_success_with_skipped_or_no_tests_is_not_accepted(self):
        for report in ("Ran 5 tests in 0.2s\n\nOK (skipped=1)", "Ran 0 tests in 0.1s\n\nOK", "OK"):
            with self.subTest(report=report), self.assertRaises(ValueError):
                gate.validate("unit", gate.check_output("unit", (report + "\nvalidate: ok\n").encode()))
        for name, text in (
            ("unit", "Ran 5 tests in 0.2s\n\nOK (skipped=1)\nvalidate: ok\n"),
            ("compose", "== compose\nNOT RUN: compose (docker not available)\n"),
            ("write", "SKIP: no EOS image\nWRITE CHECKS PASSED\n"),
        ):
            with self.subTest(name=name), self.assertRaises(gate.NotRun):
                gate.check_output(name, text.encode())
        both = b"Ran 5 tests in 0.2s\n\nFAILED (failures=1, skipped=1)\nNOT RUN: test_x: no Docker\n"
        with self.assertRaises(ValueError) as found:
            gate.check_output("unit", both)
        self.assertNotIsInstance(found.exception, gate.NotRun)

    def test_a_source_outside_the_lab_that_does_not_answer_is_not_run(self):
        record = b'{"stage":"cold_build","classification":"http_error","http_status":503}'
        for name, output, status in (
            ("sources", b"RELEASE SOURCES BLOCKED " + record, "not_run"),
            ("sources", b"RELEASE SOURCES FAILED " + record, "failed"),
            ("before", b"[1/11] Starting\nGALAXY SOURCE BLOCKED " + record, "not_run"),
            ("before", b"[1/11] Starting\n", "failed"),
        ):
            path = self.root / (name + ".json")
            path.unlink(missing_ok=True)
            with (
                self.subTest(name=name, status=status),
                patch.object(gate, "RESULTS", self.root),
                patch.object(gate, "identify", return_value=self.candidate),
                patch.object(gate, "environment", return_value={}),
                patch.object(
                    gate.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, output)
                ),
                patch.dict(os.environ),
                redirect_stdout(io.StringIO()),
            ):
                self.assertFalse(gate.execute(name))
                self.assertEqual(gate.read_json(path)["status"], status)

    def test_every_gate_is_run_and_its_script_says_what_the_gate_waits_for(self):
        script = (ROOT / "lab/release.sh").read_text("utf-8")
        loop = re.search(r"(?m)^for name in (.+); do gate ", script)[1].split()
        single = re.findall(r"(?m)^gate ([a-z]+)$", script)
        self.assertEqual(sorted(loop + single), sorted(gate.GATES))
        for name, marker in gate.MARKERS.items():
            script = "lab/ci_check.py" if name == "ci" else gate.SHELL[name][0]
            self.assertIn(marker, (ROOT / script).read_text("utf-8"), name)

    def test_verdict_names_the_reviewed_commit_and_refuses_another_tree_or_image(self):
        obs = dict.fromkeys(gate.POSITIVE["export"].split(), 1) | self.candidate
        (self.root.parent / "candidate.bundle").write_bytes(b"first")
        obs.update(source_commit="1" * 40, bundle_sha256=hashlib.sha256(b"first").hexdigest())
        self.store("export", obs)
        report = self.verdict()
        self.assertEqual({key: report[key] for key in self.basis}, self.basis)
        self.assertNotIn("export", report["failed"])
        self.basis["source"]["tree"] = "3" * 40
        self.assertIn("export", self.verdict()["failed"])
        self.basis["source"]["tree"] = "2" * 40
        self.basis["image"]["release"] = "release-20261212"
        self.assertIn("export", self.verdict()["failed"])

    def test_source_is_read_from_the_archive_itself(self):
        """The commit, and the tree that a guest gets when it commits the unpacked archive."""
        repository, judge = self.root.parent / "work", self.root.parent / "judge"
        (judge / "lab").mkdir(parents=True)
        repository.mkdir()

        def git(*args):
            identity = ("-c", "user.name=Lab", "-c", "user.email=lab@example.invalid")
            command = ["git", "-C", str(repository), *identity, *args]
            return subprocess.run(command, check=True, capture_output=True).stdout

        git("init", "-q")
        (repository / "run.sh").write_text("true\n")
        (repository / "run.sh").chmod(0o755)
        (repository / "private.env").write_text("x\n")
        git("add", "-f", ".")
        git("commit", "-qm", "Both")
        (judge / "source.tar").write_bytes(git("archive", "--format=tar", "HEAD", "--", ".", ":!*.env"))
        commit = git("rev-parse", "HEAD").decode().strip()
        git("rm", "-q", "private.env")
        (judge / "image").write_text("ubuntu.img release-20261213 " + "7" * 64 + "\n")
        (judge / "lab/release_gate.py").write_text("judge\n")
        found = gate.provenance(judge)
        self.assertEqual(found["source"]["commit"], commit)
        self.assertEqual(found["source"]["tree"], git("write-tree").decode().strip())
        self.assertEqual(found["image"]["release"], "release-20261213")
        self.assertEqual(
            found["judge"], {"lab/release_gate.py": hashlib.sha256(b"judge\n").hexdigest()}
        )

    def test_only_settings_may_differ_from_the_candidate_after_the_installation(self):
        self.assertTrue(
            gate.settings_only(["inventory/onboarding.yml", "standards/contexts/global.yml"])
        )
        for path in ("automation/write/intent.yml", "gitops/README.md", "setup.sh", "lab/okta.py"):
            self.assertFalse(gate.settings_only(["inventory/onboarding.yml", path]), path)

    def test_tools_of_a_guest_have_the_locked_versions_and_hashes(self):
        def pins(path):
            text = (ROOT / path).read_text("utf-8")
            found = dict(re.findall(r"(?m)^([a-z0-9-]+)==(\S+)", text))
            self.assertEqual(len(found), len(re.findall(r"(?m)^[a-z].*\n    --hash=sha256:", text)))
            return found

        project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
        lock = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
        locked = {row["name"]: row.get("version") for row in lock["package"]}
        tools = pins("lab/requirements.txt")
        self.assertEqual("==" + tools["uv"], project["tool"]["uv"]["required-version"])
        self.assertIn("playwright", tools)
        for name, version in pins("lab/feedback/requirements.txt").items():
            self.assertEqual(version, locked[name], name)

    def test_browser_and_controller_must_match_and_fit_one_deadline(self):
        browser = dict.fromkeys("imported rename locked excluded learned_ip_refused".split(), True) | {
            "mapped": 5,
            "seconds": 100,
            "access_events": 5,
        }
        integration = dict.fromkeys(
            "lookup_refused output_swap source_swap version_refused count_drop".split(), True
        ) | {
            "delivered": 2,
            "replay_duplicates": 0,
            "leaks": 0,
            "trace_stages": 12,
            "quarantines": 2,
            "definition_sha256": "3" * 64,
            "transaction_id": "c657bc40-d374-433e-90fc-97727f298e02",
        }
        controller = dict.fromkeys(
            "reviewed controller history_checked denied remap_reviewed rollback_verified".split(), True
        ) | {
            "job_id": 45,
            "definition_sha256": "3" * 64,
            "publication_seconds": 1700,
            "end_to_end_seconds": 1800,
        }
        self.store("browser", browser)
        self.store("integration", integration)
        for diff, status in (
            ({}, "passed"),
            ({"publication_seconds": 1700.01}, "failed"),
            ({"definition_sha256": "4" * 64}, "failed"),
            ({"reviewed": 1}, "failed"),
            ({"skipped": True}, "failed"),
        ):
            self.store("controller", controller | diff)
            with self.subTest(diff=diff):
                self.assertEqual(self.verdict()["p0"]["1"]["status"], status)
        self.store("controller", controller, candidate={"commit": "5" * 40, "tree": "2" * 40})
        self.assertIn("controller", self.verdict()["failed"])

    def test_changed_bundle_or_failed_transport_invalidates_a_success_row(self):
        bundle = self.root.parent / "candidate.bundle"
        bundle.write_bytes(b"first")
        obs = dict.fromkeys(gate.POSITIVE["export"].split(), 1) | self.candidate
        obs.update(source_commit="1" * 40, bundle_sha256=hashlib.sha256(b"first").hexdigest())
        self.store("export", obs)
        self.assertNotIn("export", self.verdict()["failed"])
        bundle.write_bytes(b"second")
        self.assertIn("export", self.verdict()["failed"])
        bundle.write_bytes(b"first")
        (self.root / "export.failed").touch()
        self.assertIn("export", self.verdict()["failed"])

    def test_disaster_recovery_requires_the_same_snapshot(self):
        meta = {"databases": 6, "snapshot": "a" * 64, "elapsed_seconds": 1.1}
        self.store("origin", meta | {"phase": "origin", "guest": "1" * 64})
        spare = meta | {"phase": "spare", "rollback_seconds": 1.2, "guest": "2" * 64}
        for diff in ({"snapshot": "b" * 64}, {"guest": "1" * 64}, {"databases": 5}):
            self.store("spare", spare | diff)
            self.assertIn("spare", self.verdict()["failed"])
        self.store("spare", spare)
        self.assertNotIn("spare", self.verdict()["failed"])

    def test_evidence_is_private_exclusive_and_strict_json(self):
        path = self.root / "unit.json"
        with patch.dict(os.environ, NETOPS_GATE_RESULT=str(path)):
            publish({"tests": 15})
            with self.assertRaises(FileExistsError):
                publish({"tests": 19})
            self.assertEqual(gate.read_json(path), {"tests": 15})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for text in ('{"tests":15,"tests":19}', '{"tests":NaN}'):
            path.write_text(text)
            with self.assertRaises(ValueError):
                gate.read_json(path)
