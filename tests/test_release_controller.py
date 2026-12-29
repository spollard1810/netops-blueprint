"""The controller accepts exactly the browser gate's export, on a process that has validated nothing yet."""

import json
import shutil
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path

from lab import release_controller as controller
from netops import api_job, api_mapping

ROOT = Path(__file__).resolve().parents[1]
DEFINITION = {
    "format": 1,
    "id": controller.NAME,
    "version": "1.0.0",
    "profile": controller.PROFILE,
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
    "overrides": {},
    "identity": "id",
    "mappings": [
        {"source": "Caption", "destination": "device.name", "transforms": []},
        {"source": "ObservedAt", "destination": "observation.timestamp", "transforms": []},
    ],
    "request": {
        "query": {},
        "headers": {},
        "timeout": 10,
        "rate": 2,
        "pagination": {"mode": "link", "max_pages": 3},
    },
}


class Bound(unittest.TestCase):
    def setUp(self):
        self.data = json.dumps(DEFINITION).encode()
        self.profile = controller.profile_for("https://guest.example.invalid")
        # The browser gate exported against its own source, so its proposal pins another profile.
        browser = controller.profile_for("https://browser.example.invalid")
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            Path("examples").mkdir()
            shutil.copy(ROOT / "examples/canonical.schema.json", "examples")
            Path("automation").mkdir()
            Path(controller.PROFILES).write_text(
                json.dumps({controller.PROFILE: browser}), encoding="utf-8"
            )
            self.exported = api_job.proposal(DEFINITION)
        self.browser_pin = api_job.digest(browser)
        # Writing the export read the schema; the call under test must not rely on that.
        api_mapping._schema.cache_clear()
        self.addCleanup(api_mapping._schema.cache_clear)

    def test_the_first_validation_of_a_process_renews_only_the_profile_pin(self):
        definition, proposal = controller.bound(self.data, self.exported, self.profile)
        self.assertEqual(definition, DEFINITION)
        self.assertEqual(
            proposal, self.exported.replace(self.browser_pin, api_job.digest(self.profile))
        )
        self.assertNotIn(self.browser_pin, proposal)

    def test_an_altered_mapping_is_not_enrolled_by_the_exported_proposal(self):
        altered = DEFINITION | {
            "mappings": [
                DEFINITION["mappings"][0] | {"transforms": [{"name": "trim"}]},
                DEFINITION["mappings"][1],
            ]
        }
        with self.assertRaisesRegex(SystemExit, "does not enroll"):
            controller.bound(json.dumps(altered).encode(), self.exported, self.profile)

    def test_a_mapping_outside_the_canonical_contract_is_refused(self):
        altered = DEFINITION | {
            "mappings": [
                DEFINITION["mappings"][0] | {"destination": "device.unknown"},
                DEFINITION["mappings"][1],
            ]
        }
        with self.assertRaises(ValueError) as refused:
            controller.bound(json.dumps(altered).encode(), self.exported, self.profile)
        self.assertNotIn("unavailable", str(refused.exception))

    def test_an_altered_proposal_is_refused(self):
        altered = self.exported.replace("access: read", "access: write")
        self.assertNotEqual(altered, self.exported)
        with self.assertRaisesRegex(SystemExit, "does not enroll"):
            controller.bound(self.data, altered, self.profile)


if __name__ == "__main__":
    unittest.main()
