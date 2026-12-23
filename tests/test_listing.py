import unittest
from ipaddress import ip_network

from netops_inventory import listing

ALLOWED = [ip_network("192.0.2.0/24")]


def row(number, **values):
    return {
        "id": number,
        "name": f"sw-{number}",
        "status": "active",
        "address": f"192.0.2.{number}",
        "platform": "ios",
        "site": "harbor",
        "role": "access",
        "model": "C9300-24T",
        "source": f"solarwinds:{number}",
        "element_id": None,
        "transit_ports": set(),
        **values,
    }


class Listing(unittest.TestCase):
    def names(self, *rows):
        devices, left_out = listing.build(rows, ALLOWED)
        return [device["name"] for device in devices], left_out

    def test_only_usable_devices_inside_the_networks_are_contacted(self):
        names, left_out = self.names(
            row(1),
            row(2, address="198.51.100.2"),
            row(3, address=None),
            row(4, status="offline"),
            row(5, platform="junos"),
            row(6, name="SW6"),
            row(7, name=None),
            row(8, platform="ion"),
        )
        self.assertEqual(names, ["sw-1"])
        self.assertEqual(left_out["sw-2"], "primary IP outside management_networks")
        self.assertEqual(left_out["sw-3"], "no primary IP")
        self.assertEqual(left_out["sw-4"], "status is offline")
        self.assertEqual(left_out["sw-5"], "platform junos is not supported")
        self.assertIn("lowercase", left_out["SW6"])
        self.assertIn("lowercase", left_out["id 7"])
        self.assertIn("ION element", left_out["sw-8"])

    def test_two_devices_with_one_address_are_both_left_out(self):
        names, left_out = self.names(row(1), row(2, address="192.0.2.1"), row(3))
        self.assertEqual(names, ["sw-3"])
        self.assertEqual(set(left_out), {"sw-1", "sw-2"})

    def test_a_retired_record_does_not_hide_its_replacement(self):
        names, _ = self.names(row(1, name="core", status="offline"), row(2, name="core"))
        self.assertEqual(names, ["core"])

    def test_a_device_solarwinds_does_not_know_is_listed(self):
        devices, _ = listing.build([row(1, source=None), row(2, source=None)], ALLOWED)
        self.assertEqual([device["source_id"] for device in devices], [None, None])


if __name__ == "__main__":
    unittest.main()
