"""tools/credentials.py: each OpenBao job policy is what the templates of its project fetch, and nothing else. And no job
prints a login."""

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from netops_inventory import source
from tools import credentials

SECRETS = credentials.load()
JOBS = yaml.safe_load(credentials.CATALOG.read_text(encoding="utf-8"))["jobs"]
ROLES = ("read", "auto", "write", "act")
API_LOGIN = "api-inventory-read/read"
API_JOB = {
    "access": "read",
    "approval": "reviewed-policy-file",
    "api_profile": "inventory_read",
    "playbook": "automation/fetch-api.yml",
}


class Pasted(unittest.TestCase):
    """What a job prints stays in Semaphore, and everybody in the project reads it."""

    def test_a_login_that_cannot_be_sent_is_not_repeated(self):
        for headers, proxy in (
            ({"Authorization": "Bearer made-up\n"}, ""),
            ({}, "http://user:made/up@proxy.example.com:8080"),
        ):
            env = {"HTTPS_PROXY": proxy, "https_proxy": proxy, "NO_PROXY": ""}
            with self.subTest(headers=headers, proxy=proxy):
                with patch.dict(os.environ, env), self.assertRaises(ValueError) as refused:
                    source.request("GET", "https://api.example.com/", headers=headers)
                self.assertNotIn("made", str(refused.exception))
                self.assertIn("Store it again", str(refused.exception))


class Policies(unittest.TestCase):
    def granted(self, paths=(), lists=(), jobs=()):
        """{role: paths in its policy} after adding `paths`, replacing job `lists` and catalog `jobs`."""
        doc = {
            **SECRETS,
            "paths": {**SECRETS["paths"], **dict(paths)},
            "jobs": {**SECRETS["jobs"], **dict(lists)},
        }
        with tempfile.TemporaryDirectory() as tmp:
            catalog = Path(tmp) / "catalog.yml"
            catalog.write_text(yaml.safe_dump({"jobs": {**JOBS, **dict(jobs)}}), encoding="utf-8")
            return {
                role: set(re.findall(r'data/([^"]+)"', credentials.policy(doc, role, catalog)))
                for role in ROLES
            }

    def test_an_operator_gets_the_logins_of_reads_and_plans_only(self):
        read = self.granted()["read"]
        # Plans of the writers, the Netdisco queue and the recorder logins stay.
        self.assertLessEqual(
            {"devices/read", "netbox/read", "solarwinds/read", "netdisco/queue", "recorders/*"}, read
        )
        self.assertFalse([p for p in read if p.endswith("/write")])
        # No job of this project lists these.
        self.assertFalse(read & {"cloudvision/read", "netbox/journal"})

    def test_an_apply_gets_only_what_a_writer_lists(self):
        write = self.granted()["write"]
        self.assertLessEqual(
            {"devices/write", "templates/write", "solarwinds/write", "netbox/write"}, write
        )
        self.assertFalse(
            write
            & {"devices/read", "netdisco/queue", "recorders/*", "settings/propose", "cloudvision/read"}
        )

    def test_a_secret_no_job_lists_reaches_no_job(self):
        added = {"unused/read": {"UNUSED": "token"}, "unused/write": {"UNUSED": "token"}}
        self.assertEqual(self.granted(paths=added), self.granted())

    def test_a_secret_of_an_automatic_job_reaches_only_the_automatic_project(self):
        before = self.granted()
        after = self.granted(
            paths={"fresh/read": {"FRESH_TOKEN": "token"}},
            lists={"onboard": [*SECRETS["jobs"]["onboard"], "fresh/read"]},
        )
        self.assertEqual(after, before | {"auto": before["auto"] | {"fresh/read"}})

    def test_an_api_login_reaches_only_the_automatic_project(self):
        roles = self.granted(
            paths={API_LOGIN: {"NETOPS_API_TOKEN": "token"}},
            lists={"api_inventory": [API_LOGIN]},
            jobs={"api_inventory": API_JOB},
        )
        self.assertEqual([role for role in ROLES if API_LOGIN in roles[role]], ["auto"])

    def test_an_api_login_is_refused_anywhere_but_alone_in_the_job_of_its_profile(self):
        paths = {
            API_LOGIN: {"NETOPS_API_TOKEN": "token"},
            "api-other-read/read": {"NETOPS_API_TOKEN": "token"},
        }
        unapproved = {key: value for key, value in API_JOB.items() if key != "approval"}
        cases = {
            "a read job": ({"onboard_check": [API_LOGIN]}, {}),
            "another automatic job": ({"onboard": [API_LOGIN]}, {}),
            "a writer": ({"sync": [API_LOGIN]}, {}),
            "a port action": ({"port_show": [API_LOGIN]}, {}),
            "an API job anyone may start": (
                {"api_inventory": [API_LOGIN]},
                {"api_inventory": unapproved},
            ),
            "another profile's login": (
                {"api_inventory": ["api-other-read/read"]},
                {"api_inventory": API_JOB},
            ),
            "a second login": (
                {"api_inventory": [API_LOGIN, "netbox/read"]},
                {"api_inventory": API_JOB},
            ),
        }
        for name, (lists, jobs) in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "API login"):
                self.granted(paths=paths, lists=lists, jobs=jobs)

    def test_two_api_jobs_never_ask_with_the_same_profile(self):
        other = {name: {"NETOPS_API_TOKEN": "token"} for name in (API_LOGIN, "api-other-read/read")}
        second = {"api_other": API_JOB | {"api_profile": "other_read"}}
        lists = {"api_inventory": [API_LOGIN], "api_other": ["api-other-read/read"]}
        self.granted(paths=other, lists=lists, jobs={"api_inventory": API_JOB} | second)
        lists["api_other"] = [API_LOGIN]
        with self.assertRaisesRegex(
            ValueError, "api_inventory and api_other have the same API profile"
        ):
            self.granted(
                paths=other, lists=lists, jobs={"api_inventory": API_JOB, "api_other": API_JOB}
            )

    def test_a_switch_or_write_login_in_the_wrong_job_is_refused(self):
        for job, path, reason in (
            ("onboard_check", "devices/read", "may not log in to switches"),
            ("onboard", "devices/read", "may not log in to switches"),
            ("onboard_check", "netbox/write", "can change something"),
            ("port_show", "devices/write", "can change something"),
            # The name does not say what these can do.
            ("port_show", "netbox/journal", "can change something"),
            ("cameras", "netdisco/queue", "can change something"),
            ("template_check", "settings/propose", "can change something"),
            ("nvr_check", "recorders/{recorder}", "can change something"),
        ):
            with self.subTest(job=job, path=path), self.assertRaisesRegex(ValueError, reason):
                self.granted(lists={job: [path]})

    def test_somebody_has_to_say_what_a_new_login_can_do(self):
        def load(**changed):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "secrets.yml"
                path.write_text(yaml.safe_dump(SECRETS | changed), encoding="utf-8")
                return credentials.load(path)

        paths = SECRETS["paths"] | {"fresh/login": {"FRESH_TOKEN": "token"}}
        with self.assertRaisesRegex(ValueError, "fresh/login.*list it under changes"):
            load(paths=paths)
        load(paths=paths, changes=SECRETS["changes"] | {"fresh/login": []})
        for wrong in ({"stray/login": []}, {"netdisco/queue": ["cameras"]}):
            with self.assertRaisesRegex(ValueError, "changes: "):
                load(changes=SECRETS["changes"] | wrong)

    def test_a_run_without_an_approval_digest_never_gets_a_write_login(self):
        for job, entry in JOBS.items():
            if entry.get("approval") != "plan-sha256":
                continue
            with self.subTest(job):
                paths = credentials.job_grant(SECRETS, job, plan=False, approved=False)["paths"]
                self.assertFalse([p for p in paths if p.endswith("/write")])

    def test_only_an_approved_apply_of_a_writer_gets_the_switch_write_login(self):
        apply = credentials.job_grant(SECRETS, "intent", plan=False, approved=True)["paths"]
        self.assertIn("devices/write", apply)
        plan = credentials.job_grant(SECRETS, "intent", plan=True, approved=True)["paths"]
        self.assertIn("devices/read", plan)
        self.assertNotIn("devices/write", plan)

    def test_a_job_that_needs_no_approval_keeps_its_write_login(self):
        grant = credentials.job_grant(SECRETS, "onboard", plan=False, approved=False)
        self.assertIn("netbox/write", grant["paths"])

    def test_only_documented_logins_may_be_missing(self):
        optional = {
            job: credentials.job_grant(SECRETS, job, plan=False, approved=True)["optional"]
            for job in JOBS
        }
        self.assertEqual(
            {job: paths for job, paths in optional.items() if paths},
            {
                "backup": ["ion/read", "panos/read"],
                "backup_api": ["ion/read", "panos/read"],
                "intent": ["templates/write"],
            },
        )

    def test_a_run_is_refused_the_grants_that_no_policy_would_hold(self):
        for job, path, reason in (
            ("onboard_check", "devices/read", "may not log in to switches"),
            ("onboard_check", "netbox/write", "can change something"),
        ):
            doc = {**SECRETS, "jobs": {**SECRETS["jobs"], job: [path]}}
            with self.subTest(job=job, path=path), self.assertRaisesRegex(ValueError, reason):
                credentials.job_grant(doc, job, plan=False, approved=True)
        with self.assertRaisesRegex(ValueError, "add stray"):
            credentials.job_grant(SECRETS, "stray", plan=False, approved=True)

    def test_two_logins_for_the_same_variables_are_refused(self):
        for job, paths in {
            "intent": ["netbox/read", "netbox/write"],
            "port_bounce": ["devices/read", "devices/write"],
            "onboard": ["netbox/journal", "netbox/write"],
        }.items():
            with self.subTest(job), self.assertRaisesRegex(ValueError, "competing logins"):
                self.granted(lists={job: paths})

    def test_the_archive_key_cannot_be_listed(self):
        """Every plan of a job that lists archive/write would otherwise read it."""
        with self.assertRaisesRegex(ValueError, "people only"):
            self.granted(paths={"archive/read": {"AGE_IDENTITY": "age_identity"}})

    def test_an_entry_beside_the_recorder_wildcard_is_refused(self):
        with self.assertRaisesRegex(ValueError, "wildcard"):
            self.granted(paths={"recorders/master": {"MASTER": "password"}})

    def test_a_job_the_projects_cannot_place_is_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown approval"):
            self.granted(jobs={"onboard": JOBS["onboard"] | {"approval": "reviewed"}})
        with self.assertRaisesRegex(ValueError, "different jobs"):
            self.granted(lists={"stray": ["netbox/read"]})


if __name__ == "__main__":
    unittest.main()
