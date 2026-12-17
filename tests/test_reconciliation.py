import unittest
from copy import deepcopy

from automation.reconcile import Cycle, validate
from lab.swis import Orion


class Reconciliation(unittest.TestCase):
    def setUp(self):
        self.orion = Orion()
        self.enroll = {
            "device_id": 73,
            "name": "access-14",
            "address": "192.0.2.140",
            "serial": "ABC123",
            "engine_id": 1,
        }
        self.policy = {"source": "orion", "mode": "apply", "import": [], "enroll": [self.enroll]}
        self.device = {
            "id": 73,
            "name": "access-14",
            "serial": "ABC123",
            "status": {"value": "active"},
            "primary_ip4": {"address": "192.0.2.140/32"},
            "tags": [{"slug": "solarwinds-approved"}],
            "custom_fields": {"owner": "mine"},
        }

    def cycle(self):
        def nb(method, path, data):
            if path == "dcim/devices":
                rows = (
                    [self.device]
                    if self.device["custom_fields"].get("orion_key") == data["cf_orion_key"]
                    else []
                )
                return {"count": len(rows), "results": rows}
            self.assertEqual(path, "dcim/devices/73")
            if method == "PATCH":
                self.device["custom_fields"].update(data["custom_fields"])
            return self.device

        def swis(action, payload):
            if action == "Query":
                return {"results": self.orion.query(payload["query"], payload["parameters"])}
            if self.orion.fail_on == action:
                raise RuntimeError("incomplete")
            return self.orion.create(action.removeprefix("Create/"), payload)

        return Cycle(nb, swis, self.policy).run()

    def test_disabled_or_mismatched_intent_cannot_enroll(self):
        original = deepcopy(self.device)
        for override in [
            {"tags": []},
            {"tenant": {"id": 1}},
            {"serial": "other"},
            {"name": "another"},
            {"status": {"value": "planned"}},
            {"primary_ip4": None},
            {"custom_fields": {"orion_key": "other:10"}},
        ]:
            with self.subTest(override=override):
                self.device = original | override
                self.assertTrue(self.cycle()["conflicts"])
                self.assertEqual(len(self.orion.nodes), 13)

    def test_complete_missing_pollers_but_do_not_reenable(self):
        self.orion.fail_on = "Create/Orion.Pollers"
        with self.assertRaises(RuntimeError):
            self.cycle()
        self.assertEqual(self.device["custom_fields"], {"owner": "mine", "orion_key": "orion:14"})
        self.orion.fail_on = None
        self.assertEqual(self.cycle()["created_pollers"], 2)
        self.assertFalse(any(self.cycle().values()))
        self.orion.pollers[0]["Enabled"] = False
        self.assertTrue(self.cycle()["conflicts"])
        self.assertFalse(self.orion.pollers[0]["Enabled"])
        self.orion.nodes.pop()
        self.assertTrue(self.cycle()["conflicts"])
        self.assertEqual(len(self.orion.nodes), 13)

    def test_collision_and_disjoint_scopes(self):
        self.orion.nodes[0]["IPAddress"] = self.enroll["address"]
        self.assertTrue(self.cycle()["conflicts"])
        self.assertNotIn("orion_key", self.device["custom_fields"])
        self.policy["import"] = [
            {
                "node_id": 1,
                "name": "different",
                "address": self.enroll["address"],
                "machine_type": "C9300",
                "role": "access",
                "site": "harbor",
                "device_type": "c9300",
            }
        ]
        with self.assertRaisesRegex(ValueError, "overlapping"):
            validate(self.policy)
