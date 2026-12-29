import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml
from jinja2 import Environment
from jinja2.nativetypes import NativeEnvironment

from netops import api_fetch, api_job

ROOT = Path(__file__).resolve().parents[1]
DEFINITION = {
    "format": 1,
    "id": "device_inventory",
    "version": "1.0.0",
    "profile": "inventory_read",
    "operation": {
        "method": "GET",
        "path": "/devices",
        "status": "200",
        "media": "application/json",
        "api_version": "2.0",
        "records": "data.devices",
        "fields": [
            {"path": "id", "type": "integer", "required": True},
            {"path": "Caption", "type": "string", "required": True},
            {"path": "ObservedAt", "type": "string", "required": True},
        ],
    },
    "overrides": {"Caption": {"label": "Name", "required": True}},
    "identity": "id",
    "mappings": [
        {"source": "Caption", "destination": "device.name", "transforms": [{"name": "trim"}]},
        {"source": "ObservedAt", "destination": "observation.timestamp", "transforms": []},
    ],
    "request": {
        "query": {},
        "headers": {},
        "timeout": 10,
        "rate": 1,
        "pagination": {"mode": "none", "max_pages": 1},
    },
}
PROFILE = {
    "id": "inventory_read",
    "path": "/devices",
    "url": "https://inventory.example.invalid",
    "auth": "bearer",
    "owner": "network",
    "timeout": 10,
    "rate": 1,
    "max_pages": 10,
    "query": {},
    "headers": {},
}


def sha256(definition):
    """The digest a reviewer pins, written out here so that the format cannot change unnoticed."""
    text = json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def reordered(value):
    if isinstance(value, dict):
        return {key: reordered(item) for key, item in reversed(value.items())}
    return [reordered(item) for item in value] if isinstance(value, list) else value


JOB = {
    "access": "read",
    "approval": "reviewed-policy-file",
    "api_profile": "inventory_read",
    "survey": [],
    "playbook": "automation/fetch-api.yml",
    "definition_sha256": sha256(DEFINITION),
    "profile_sha256": sha256(PROFILE),
}
LOGIN = "api-inventory-read/read"
REMAPPED = DEFINITION | {
    "mappings": [
        {"source": "Caption", "destination": "device.name", "transforms": []},
        DEFINITION["mappings"][1],
    ]
}
SAMPLE_TIMES = ("2026-01-02T03:04:05Z", "2026-01-02T03:05:06Z")


def page(*captions):
    rows = [
        {"id": index + 1, "Caption": text, "ObservedAt": SAMPLE_TIMES[index]}
        for index, text in enumerate(captions)
    ]
    return [{"data": {"devices": rows}}]


class ApiJob(unittest.TestCase):
    """Runs in a scratch checkout: one definition, its catalog job and its approved profile."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.chdir(self.root))
        Path("examples").mkdir()
        shutil.copy(ROOT / "examples/canonical.schema.json", "examples")
        self.write("inventory/integrations/device_inventory.json", DEFINITION)
        self.enroll(JOB)
        self.write("automation/api-profiles.json", {"inventory_read": PROFILE})
        self.output = self.root / "private/device_inventory.json"

    def write(self, path, document):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(document), encoding="utf-8")

    def main(self, *argv):
        """(status, log). The job publishes stdout only, so nothing but --check may report on stderr."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = api_job.main([str(item) for item in argv])
        if "--check" in argv:
            return status, out.getvalue() + err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return status, out.getvalue()

    def fetch(self, **behaviour):
        return mock.patch.object(api_fetch, "fetch", **behaviour)

    def enroll(self, job, *logins):
        self.write("automation/catalog.yml", {"jobs": {"api_device_inventory": job}})
        self.write(
            "automation/secrets.yml", {"jobs": {"api_device_inventory": list(logins or [LOGIN])}}
        )

    def assert_held(self, reason=""):
        """Both the step before the credentials and the run itself refuse; nothing is requested or written."""
        with self.fetch() as fetch:
            for argv in (
                ["--preflight", "device_inventory"],
                ["--preflight", "device_inventory", "--output", self.output],
                ["device_inventory", "--output", self.output],
            ):
                status, log = self.main(*argv)
                self.assertEqual(status, 1, log)
                self.assertIn(reason, log)
            fetch.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_a_complete_run_publishes_the_canonical_records_and_logs_none_of_them(self):
        with self.fetch(return_value=page(" switch-one ")):
            status, log = self.main("device_inventory", "--output", self.output)
        self.assertEqual(status, 0, log)
        records = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual([record["device"]["name"] for record in records], ["switch-one"])
        self.assertEqual(records[0]["observation"], {"timestamp": SAMPLE_TIMES[0]})
        self.assertIn(records[0]["transaction_id"], log)
        self.assertNotIn("switch-one", log)
        self.assertNotIn(self.output.name, log)
        if os.name == "posix":
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_the_profile_says_who_saw_the_records_and_whether_their_ids_stay(self):
        profile = PROFILE | {"origin": "urn:solarwinds:orion", "stable_ids": True}
        self.write("automation/api-profiles.json", {"inventory_read": profile})
        self.enroll(JOB | {"profile_sha256": sha256(profile)})
        first = page("switch-one", "switch-two")
        with self.fetch(return_value=first):
            self.assertEqual(self.main("device_inventory", "--output", self.output)[0], 0)
        records = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual({r["source"]["origin"] for r in records}, {"urn:solarwinds:orion"})
        other = page("switch-one", "switch-two")
        for row in other[0]["data"]["devices"]:
            row["id"] += 100
        with self.fetch(return_value=other):
            status, log = self.main("device_inventory", "--output", self.output)
        self.assertEqual(status, 1)
        self.assertIn("code ids_missing", log)
        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8")), records)

    def test_a_denied_login_suspends_the_profile_before_anything_is_sent_again(self):
        with (
            mock.patch.dict(os.environ, {"NETOPS_API_ALERT_URL": ""}),
            self.fetch(side_effect=api_fetch.AuthorizationFailure(403, 2)) as fetch,
        ):
            status, log = self.main("device_inventory", "--output", self.output)
            self.assertEqual(status, 1, log)
            self.assertIn("auth_denied", log)
            self.assertIn("transaction ", log)
            for argv in (
                ["--preflight", "device_inventory", "--output", self.output],
                ["device_inventory", "--output", self.output],
            ):
                with self.subTest(argv=argv[0]):
                    status, log = self.main(*argv)
                    self.assertEqual(status, 1, log)
                    self.assertIn("refused: ", log)
            fetch.assert_called_once()
        self.assertFalse(self.output.exists())

    def test_the_login_grant_is_empty_exactly_for_a_profile_without_authentication(self):
        for auth, granted in (("bearer", []), ("none", [LOGIN])):
            self.write("automation/api-profiles.json", {"inventory_read": PROFILE | {"auth": auth}})
            self.write("automation/secrets.yml", {"jobs": {"api_device_inventory": granted}})
            with self.subTest(auth=auth):
                self.assert_held("login grant does not match")

    def test_an_incomplete_run_keeps_the_previous_snapshot(self):
        self.output.parent.mkdir()
        self.output.write_text("previous", encoding="utf-8")
        cases = {
            "one rejected row": {"return_value": page("switch-one", ["private-value"])},
            "no records": {"return_value": page()},
            "failed collection": {"side_effect": ValueError("response was incomplete")},
            "unexpected failure": {"side_effect": RuntimeError("private-value")},
        }
        for name, behaviour in cases.items():
            with self.subTest(name), self.fetch(**behaviour):
                status, log = self.main("device_inventory", "--output", self.output)
                self.assertEqual(status, 1)
                self.assertIn("refused: ", log)
                self.assertNotIn("private-value", log)
                self.assertEqual(self.output.read_text(encoding="utf-8"), "previous")
                self.assertEqual(list(self.output.parent.glob(".snapshot-*")), [])

    def test_nothing_is_fetched_unless_the_catalog_job_is_bound_to_the_profile(self):
        changes = {
            "another profile": {"api_profile": "other_read"},
            "launch answers": {"survey": ["branch"]},
            "another playbook": {"playbook": "automation/run.yml"},
        }
        for name, change in changes.items():
            self.enroll(JOB | change)
            with self.subTest(name):
                self.assert_held("enrollment does not match")

    def test_nothing_is_fetched_without_the_reviewed_file_approval(self):
        jobs = {"absent": {key: value for key, value in JOB.items() if key != "approval"}}
        for wrong in ("", None, "plan-sha256", "port-rules"):
            jobs[repr(wrong)] = JOB | {"approval": wrong}
        for name, job in jobs.items():
            self.enroll(job)
            # api_fetch.fetch is the only reader of the login and the only sender of requests.
            with self.subTest(name):
                self.assert_held()

    def test_a_changed_mapping_or_an_unreviewed_digest_is_held(self):
        self.write("inventory/integrations/device_inventory.json", REMAPPED)
        self.assert_held("differs from the definition_sha256")
        self.write("inventory/integrations/device_inventory.json", DEFINITION)
        unpinned = {key: value for key, value in JOB.items() if key != "definition_sha256"}
        for name, job in {"absent": unpinned, "another": JOB | {"definition_sha256": "0" * 64}}.items():
            self.enroll(job)
            with self.subTest(name):
                self.assert_held("differs from the definition_sha256")

    def test_layout_and_key_order_keep_the_reviewed_digest(self):
        path = Path("inventory/integrations/device_inventory.json")
        path.write_text(json.dumps(reordered(DEFINITION), indent=4), encoding="utf-8")
        self.assertEqual(self.main("--preflight", "device_inventory")[0], 0)
        with self.fetch(return_value=page("switch-one")):
            self.assertEqual(self.main("device_inventory", "--output", self.output)[0], 0)

    def test_reusing_a_profile_name_cannot_redirect_the_login(self):
        for change in ({"url": "https://other.example.invalid"}, {"rate": 2}, {"owner": "other"}):
            self.write("automation/api-profiles.json", {"inventory_read": PROFILE | change})
            with self.subTest(change=change):
                self.assert_held("profile_sha256")
        self.write("automation/api-profiles.json", {"inventory_read": {}})
        self.assertEqual(self.main("--check")[0], 1)

    def test_an_enrollment_cannot_be_moved_to_another_profile(self):
        other = PROFILE | {"id": "other_read"}
        self.write("automation/api-profiles.json", {"inventory_read": PROFILE, "other_read": other})
        with self.subTest("definition, job and grant moved, digest kept"):
            moved = DEFINITION | {"profile": "other_read"}
            self.write("inventory/integrations/device_inventory.json", moved)
            self.enroll(JOB | {"api_profile": "other_read"}, "api-other-read/read")
            self.assert_held("differs from the definition_sha256")
        self.write("inventory/integrations/device_inventory.json", DEFINITION)
        for name, logins in {
            "another profile's login": ["api-other-read/read"],
            "an added login": [LOGIN, "netbox/write"],
        }.items():
            self.enroll(JOB, *logins)
            with self.subTest(name):
                self.assert_held("login grant does not match")

    def test_rollback_needs_the_definition_and_its_digest_to_agree(self):
        self.enroll(JOB | {"definition_sha256": sha256(REMAPPED)})
        self.assert_held("differs from the definition_sha256")  # release ahead of the settings
        self.write("inventory/integrations/device_inventory.json", REMAPPED)
        self.assertEqual(self.main("--preflight", "device_inventory")[0], 0)
        self.enroll(JOB)
        self.assert_held("differs from the definition_sha256")  # release reverted, settings not yet
        self.write("inventory/integrations/device_inventory.json", DEFINITION)
        with self.fetch(return_value=page("switch-one")):
            self.assertEqual(self.main("device_inventory", "--output", self.output)[0], 0)

    def test_review_modes_need_no_credential_and_write_nothing(self):
        def files():
            return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

        with self.fetch(side_effect=AssertionError("review must stay offline")):
            before = files()
            self.assertEqual(self.main("--preflight", "device_inventory")[0], 0)
            self.assertEqual(
                self.main("--preflight", "device_inventory", "--output", self.output)[0], 0
            )
            self.assertEqual(files(), before)
            # A draft that no release has reviewed yet is still checkable, but not runnable.
            self.write("inventory/integrations/device_inventory.json", REMAPPED)
            self.assertEqual(self.main("--check")[0], 0)
            self.assertEqual(self.main("--preflight", "device_inventory")[0], 1)
        for argv in (
            ["--check", "--preflight", "device_inventory"],
            ["--check", "--output", "y"],
        ):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.main(*argv)

    def test_only_a_definition_of_the_integrations_directory_is_read(self):
        self.write("inventory/outside.json", DEFINITION)
        for name in ("../outside", str(self.root / "inventory/outside")):
            with self.subTest(name), self.fetch() as fetch:
                status, log = self.main("--preflight", name)
                self.assertEqual(status, 1)
                self.assertIn("lower snake case", log)
                self.assertEqual(self.main(name)[0], 1)
                fetch.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "creating links needs privileges elsewhere")
    def test_a_linked_definition_is_held(self):
        self.write("inventory/outside.json", DEFINITION)
        path = Path("inventory/integrations/device_inventory.json")
        path.unlink()
        path.symlink_to("../outside.json")
        self.assert_held("must not be a link")

    def test_the_playbook_checks_the_approval_before_it_fetches_any_credential(self):
        play = yaml.safe_load((ROOT / "automation/fetch-api.yml").read_text(encoding="utf-8"))[0]
        gates = [
            index
            for index, task in enumerate(play["tasks"])
            if "catalog.jobs[operation].approval | default('') == 'reviewed-policy-file'"
            in task.get("ansible.builtin.assert", {}).get("that", [])
        ]
        logins = [
            index for index, task in enumerate(play["tasks"]) if "_secrets.yml" in json.dumps(task)
        ]
        preflights = [
            index
            for index, task in enumerate(play["tasks"])
            if "--preflight" in task.get("ansible.builtin.command", {}).get("argv", [])
        ]
        self.assertEqual((len(gates), len(preflights), len(logins)), (1, 1, 1))
        for gate in (gates[0], preflights[0]):
            self.assertLess(gate, logins[0])
            for escape in ("ignore_errors", "failed_when", "when"):
                self.assertNotIn(escape, play["tasks"][gate])

    def test_the_playbook_asks_about_the_file_it_writes_and_says_who_started_it(self):
        play = yaml.safe_load((ROOT / "automation/fetch-api.yml").read_text(encoding="utf-8"))[0]
        blocks = [task for part in play["tasks"] for task in (part, *part.get("block", ()))]
        preflight, run = (task for task in blocks if "ansible.builtin.command" in task)
        native, plain = NativeEnvironment(), Environment()
        file = "/var/lib/semaphore/netops-api/device_inventory.json"
        for semaphore, task, by in (
            ({"semaphore_vars": {"task_details": {"id": 42, "username": "alice"}}}, "42", "alice"),
            ({"semaphore_vars": {"task_details": {"id": 43, "username": ""}}}, "43", ""),
            ({}, "", ""),
        ):
            started = native.from_string(play["vars"]["started"]).render(semaphore)
            known = {
                "operation": "api_device_inventory",
                "ansible_playbook_python": "python",
                "started": started,
            }
            asked = [
                native.from_string(part).render(known)
                for part in preflight["ansible.builtin.command"]["argv"]
            ]
            argv = native.from_string(run["ansible.builtin.command"]["argv"]).render(known)
            environment = {
                name: plain.from_string(value).render(known)
                for name, value in run["environment"].items()
            }
            with (
                self.subTest(task=task),
                mock.patch.dict(os.environ, environment),
                mock.patch.object(api_job.api_runtime, "Run", side_effect=ValueError("no")) as begun,
            ):
                # Exactly these words: older code in the image refuses an argument it does not know.
                module = ["python", "-m", "netops.api_job"]
                self.assertEqual(asked, [*module, "--preflight", "device_inventory", "--output", file])
                self.assertEqual(argv, [*module, "device_inventory", "--output", file])
                self.main(*argv[3:])
                begun.assert_called_once_with(Path(file).parent, DEFINITION, PROFILE, task=task, by=by)

    def test_check_validates_every_definition_without_profiles_or_enrollment(self):
        Path("automation/catalog.yml").unlink()
        Path("automation/secrets.yml").unlink()
        Path("automation/api-profiles.json").unlink()
        with self.fetch(side_effect=AssertionError("check must stay offline")):
            self.assertEqual(self.main("--check")[0], 0)
            self.write("inventory/integrations/other.json", DEFINITION | {"private-value": 1})
            status, log = self.main("--check")
        self.assertEqual(status, 1)
        self.assertIn("2 integration definitions checked, 1 invalid", log)
        self.assertNotIn("private-value", log)

    def test_the_proposal_enrolls_one_job_with_only_its_profile_login(self):
        for auth, variables in (
            ("bearer", {"NETOPS_API_TOKEN"}),
            ("basic", {"NETOPS_API_USER", "NETOPS_API_PASSWORD"}),
            ("none", set()),
        ):
            self.write("automation/api-profiles.json", {"inventory_read": PROFILE | {"auth": auth}})
            with self.subTest(auth=auth):
                catalog, secrets = yaml.safe_load_all(api_job.proposal(DEFINITION))
                job = catalog["jobs"]["api_device_inventory"]
                expected = JOB | {"profile_sha256": sha256(PROFILE | {"auth": auth})}
                self.assertLessEqual(expected.items(), job.items())
                self.assertNotIn("schedule", job)
                granted = secrets["jobs"]["api_device_inventory"]
                self.assertEqual(granted, list(secrets.get("paths", {})))
                self.assertEqual(
                    {name for path in granted for name in secrets["paths"][path]}, variables
                )
                # The proposed entry is one the runner accepts.
                self.write("automation/catalog.yml", catalog)
                self.write("automation/secrets.yml", secrets)
                with self.fetch(return_value=page("switch-one")):
                    self.assertEqual(self.main("device_inventory")[0], 0)


if __name__ == "__main__":
    unittest.main()
