"""The single secret-free operator file (tools.environment)."""

import json
import unittest

from netops_inventory.model import load
from tools import environment


class Settings(unittest.TestCase):
    def setUp(self):
        self.cfg = load(environment.SAMPLE)

    def test_reject_credentials_and_cross_role_settings(self):
        for field, value in [
            ("archive", "ssh://git:pw@invalid/repo.git"),
            ("project", "https://personal.invalid/blueprint"),
            ("project", self.cfg["git"]["archive"]),
            ("known_hosts", "/tmp/../key"),
        ]:
            with self.assertRaises(ValueError):
                environment.validate(self.cfg | {"git": self.cfg["git"] | {field: value}})
        # Credentials belong in OpenBao (automation/secrets.yml), never in the operator file.
        with self.assertRaises(ValueError):
            environment.validate(
                self.cfg | {"settings": self.cfg["settings"] | {"DEVICE_PASSWORD": "x"}}
            )
        with self.assertRaises(ValueError):
            environment.validate(self.cfg | {"profiles": {}})

    def test_describe_names_storage_without_values(self):
        plan = environment.describe(environment.validate(self.cfg))
        self.assertEqual(plan["sources"]["monitor"], "netops/sources/monitor")
        self.assertEqual(
            plan["jobs"]["devices/write"]["fields"], ["known_hosts", "password", "username"]
        )
        self.assertNotIn("@file", json.dumps(plan))


if __name__ == "__main__":
    unittest.main()
