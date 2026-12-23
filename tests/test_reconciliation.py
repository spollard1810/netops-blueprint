import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from automation.reconcile import Cycle, clients, validate
from lab.swis import Orion
from netops_inventory.model import inventory, load
from tools.site_policy import waves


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

    def test_credentials_come_from_the_job_environment_over_https_without_redirects(self):
        env = {
            "NETBOX_URL": "https://netbox.example/",
            "NETBOX_TOKEN": "nbt_k.v",
            "SWIS_URL": "https://orion.example:17774",
            "SWIS_USER": "reader",
            "SWIS_PASSWORD": "pw",
            "REQUESTS_CA_BUNDLE": "/etc/netops/caddy-root.crt",
        }
        session = Mock()
        session.request.return_value = Mock(status_code=200, json=lambda: {"results": []})
        nb, swis = clients(env, session)
        nb("GET", "dcim/devices", {"name": "x"})
        swis("Query", {"query": "SELECT 1", "parameters": {}})
        netbox, orion = session.request.call_args_list
        self.assertEqual(netbox.args, ("GET", "https://netbox.example/api/dcim/devices/"))
        self.assertEqual(netbox.kwargs["headers"], {"Authorization": "Bearer nbt_k.v"})
        self.assertEqual(orion.kwargs["auth"], ("reader", "pw"))
        for call in (netbox, orion):
            self.assertIs(call.kwargs["allow_redirects"], False)
            self.assertEqual(call.kwargs["verify"], "/etc/netops/caddy-root.crt")
        session.request.return_value = Mock(status_code=403)
        with self.assertRaisesRegex(RuntimeError, "NetBox HTTP 403"):
            nb("GET", "dcim/devices", {})
        with self.assertRaisesRegex(RuntimeError, "HTTPS"):
            clients(env | {"SWIS_URL": "http://orion.example"}, session)

    def test_unowned_node_after_partial_create_never_auto_binds(self):
        self.orion.create(
            "Orion.Nodes",
            {
                "IPAddress": self.enroll["address"],
                "Caption": self.enroll["name"],
                "EngineID": 1,
                "ObjectSubType": "ICMP",
            },
        )
        result = self.cycle()
        self.assertTrue(result["conflicts"])
        self.assertNotIn("orion_key", self.device["custom_fields"])
        self.assertEqual(len(self.orion.nodes), 14)
        self.assertFalse(self.orion.pollers)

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

    def test_site_plans_are_bounded_and_do_not_admit_discovery(self):
        scope = load(Path("examples/appliance/site.yml"))
        devices = inventory(Path("examples/inventory.yml"))
        rows = load(Path("connectors/solarwinds/sample.json"))
        docs = waves(scope, devices, rows)
        self.assertEqual([[i["node_id"] for i in doc["import"]] for doc in docs], [[1, 8], [12]])
        self.assertTrue(all(d["mode"] == "plan" and not d["enroll"] for d in docs))
        self.assertEqual(docs, waves(scope, devices, list(reversed(rows))))
        for wrong in (
            rows[1:],
            rows + [dict(rows[0], NodeID=70)],
            [dict(rows[0], MachineType="Other"), *rows[1:]],
        ):
            with self.assertRaises(ValueError):
                waves(scope, devices, wrong)
        with self.assertRaises(ValueError):
            waves(scope | {"wave_size": 101}, devices, rows)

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
