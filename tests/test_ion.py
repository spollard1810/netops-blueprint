import json
import os
import re
import unittest
from ipaddress import ip_network
from pathlib import Path
from unittest.mock import patch

import requests

from connectors.ion import connector
from lab.ion import ROUTER, simulator
from netops_inventory import onboard
from netops_inventory.model import Device

DEVICE = Device("branch-ion-1", "", "ion", "harbor", "sdwan", "ION 3200", None, ROUTER)


class Ion(unittest.TestCase):
    def setUp(self):
        context = simulator()
        self.tenant, env = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_routers_become_devices_without_a_management_address(self):
        fields = connector.load_mapping("none")
        rows, _ = connector.read(fields)
        placed = onboard.place(connector.records(rows, fields), [ip_network("192.0.2.0/24")])
        router, spare = placed["devices"]
        self.assertEqual(
            (router["id"], router["name"], router["site"], router["platform"], router["blocking"]),
            (ROUTER, "branch-ion-1", "harbor", "ion", []),
        )
        self.assertEqual((spare["site"], spare["notes"]), ("unplaced", ["source gives no site"]))

    def test_an_expired_token_is_replaced(self):
        client = connector.Client()
        client.items("v3.2/api/elements")
        self.tenant.tokens.clear()
        self.assertEqual(len(client.items("v3.2/api/elements")), 2)

    def test_a_partial_list_is_refused(self):
        self.tenant.partial = True
        with self.assertRaisesRegex(ValueError, "only part"):
            connector.read(connector.load_mapping("none"))

    def test_a_wrong_login_says_what_to_check_and_nothing_else(self):
        with (
            patch.dict(os.environ, ION_CLIENT_SECRET="secret-canary"),
            self.assertRaisesRegex(ValueError, "client ID, client secret and TSG ID") as caught,
        ):
            connector.read(connector.load_mapping("none"))
        self.assertNotIn("secret-canary", str(caught.exception))

    def test_facts_and_an_archive_that_changes_only_with_the_configuration(self):
        facts, first = connector.collect(DEVICE, True)
        self.assertEqual(
            (facts.model, facts.serial, facts.version), ("ION 3200", "ION0000001", "6.4.1-b6")
        )
        self.tenant.elements[0]["connected"] = False
        self.tenant.interfaces.reverse()
        self.assertEqual(connector.collect(DEVICE, True)[1], first)
        self.tenant.interfaces[0]["mtu"] = 1400
        self.assertNotEqual(connector.collect(DEVICE, True)[1], first)
        self.assertEqual(
            set(json.loads(first)) & {"interfaces", "wan_links", "bgp_peers"},
            {"interfaces", "wan_links", "bgp_peers"},
        )

    def test_details_in_our_terms_hold_no_secret(self):
        (number, network, reason), (_, none, why) = connector.details([ROUTER, "16500000000000002"])
        self.assertEqual((number, reason, none), (ROUTER, None, None))
        self.assertIn("not assigned", why)
        ports = {port["name"]: port for port in network["interfaces"]}
        self.assertEqual(ports["1"]["addresses"], ["203.0.113.6/29"])
        self.assertEqual(
            (ports["5.10"]["kind"], ports["5.10"]["addresses"]), ("virtual", ["10.20.10.1/24"])
        )
        self.assertFalse(ports["4"]["enabled"])
        self.assertEqual(network["networks"], [{"name": "Users", "prefix": "10.20.10.0/24"}])
        self.assertEqual(
            network["circuits"][1],
            {
                "name": "MPLS",
                "provider": "Carrier B",
                "kind": "Private WAN",
                "down_kbps": 20500,
                "up_kbps": 20500,
            },
        )
        self.assertNotIn("CANARY", json.dumps(network))

    def test_a_router_that_cannot_be_read_costs_no_other_its_details(self):
        asked, real = [], connector.Client.call
        broken = {
            "1": ValueError("Palo Alto returned only part of interfaces"),
            "2": requests.ReadTimeout("port 443"),
            "3": requests.JSONDecodeError("Expecting value", "<html>", 0),
        }

        def call(client, method, path, **body):
            number = path.rpartition("/")[2]
            asked.append(number)
            if number in broken:
                raise broken[number]
            return real(client, method, path, **body)

        with patch.object(connector.Client, "call", call):
            found = {number: why for number, _, why in connector.details(["1", "2", "3", ROUTER])}
            self.assertEqual(
                found,
                {
                    "1": "Palo Alto returned only part of interfaces",
                    "2": "no answer (ReadTimeout)",
                    "3": "no answer (JSONDecodeError)",
                    ROUTER: None,
                },
            )
            # When nothing answers any more, a run must not wait for every router.
            asked.clear()
            broken |= {str(n): requests.ConnectTimeout() for n in range(10, 300)}
            found = [why for _, _, why in connector.details([str(n) for n in range(10, 300)])]
        self.assertEqual((len(found), asked), (290, ["10", "11", "12"]))
        self.assertIn("not asked", found[-1])

    def test_a_router_without_a_site_is_an_answer_too(self):
        def call(client, method, path, **body):
            if path.endswith("/5"):
                return {"site_id": connector.UNASSIGNED}
            raise requests.ReadTimeout

        with patch.object(connector.Client, "call", call):
            found = [why for _, _, why in connector.details(["1", "2", "5", "3", "4"])]
        self.assertEqual(found[3:], ["no answer (ReadTimeout)"] * 2)

    def test_status(self):
        status = connector.status(DEVICE)
        self.assertEqual((status["connected"], status["bgp"][0]["state"]), (True, "Established"))
        self.assertEqual(
            [(v["to"], v["circuit"], v["status"]) for v in status["vpn"]],
            [("Datacenter", "ISP A fiber", "up"), ("Datacenter", "MPLS", "down")],
        )
        self.assertNotIn("CANARY", json.dumps(status))


class Versions(unittest.TestCase):
    def test_every_call_uses_a_version_palo_alto_publishes(self):
        """versions.txt lists the calls we use as in Palo Alto's published API description (its header says how)."""
        source = Path(connector.__file__).read_text(encoding="utf-8")
        published = {
            line
            for line in Path(connector.__file__)
            .with_name("versions.txt")
            .read_text("utf-8")
            .splitlines()
            if line[:1] == "v"
        }
        used = set()
        for version, path in re.findall(r'"/?(?:sdwan/)?(v\d+\.\d+)/([^"]+)"', source):
            path = path.replace("{router}", "api/sites/{}/elements/{}").replace(
                "{site}", "api/sites/{}"
            )
            used.add(f"{version}/{re.sub(r'{[^}]*}', '{}', path)}")
        self.assertGreater(len(used), 12)
        self.assertEqual(used - published, set())


if __name__ == "__main__":
    unittest.main()
