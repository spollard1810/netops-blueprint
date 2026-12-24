import unittest
from itertools import count

from netops_inventory import bridges, endpoints


class Network:
    """Switches joined by links; every switch learns every MAC on the port that leads to it, as real ones do."""

    def __init__(self, *links, desks=2):
        """links: ((switch, port), (switch, port), "air" or "cable")"""
        self.links, number = links, count(1)
        switches = sorted({end[0] for a, b, _ in links for end in (a, b)})
        self.access_points = {end for a, b, kind in links if kind == "air" for end in (a, b)}
        self.uplinks = {end for a, b, kind in links if kind == "cable" for end in (a, b)}
        self.own, self.rows = {}, []
        for home in switches:
            self.own[mac := f"00:00:00:00:00:{next(number):02x}"] = home
            self.learn(home, mac, None)
            for desk in range(desks):
                self.learn(home, f"00:00:00:00:00:{next(number):02x}", f"desk{desk}")

    def learn(self, home, mac, port):
        todo, done = [(home, port)], set()
        while todo:
            switch, port = todo.pop()
            if switch in done:
                continue
            done.add(switch)
            if port:
                self.rows.append(
                    {"mac": mac, "switch": switch, "port": port, "seen": len(done), "vlan": 10}
                )
            for a, b, _ in self.links:
                for near, far in ((a, b), (b, a)):
                    if near[0] == switch:
                        todo.append(far)

    def infer(self):
        located = endpoints.locate(self.rows, self.uplinks, set(self.own), self.access_points)
        found = bridges.infer(self.rows, self.access_points, self.own, located)
        return {link["ends"]: link["sure"] for link in found}


class Bridges(unittest.TestCase):
    def test_a_bridge_and_a_switch_cabled_behind_it(self):
        """SW1 - AP1 ~ AP2 - SW2 - SW3"""
        ends = (("sw1", "Gi10"), ("sw2", "Gi24"))
        network = Network((*ends, "air"), (("sw2", "Gi48"), ("sw3", "Gi48"), "cable"))
        self.assertEqual(network.infer(), {ends: True})

    def test_the_switches_own_addresses_are_enough(self):
        ends = (("sw1", "Gi10"), ("sw2", "Gi24"))
        self.assertEqual(Network((*ends, "air"), desks=0).infer(), {ends: True})

    def test_two_bridges_in_a_row_are_not_one_long_one(self):
        first = (("sw1", "Gi10"), ("sw2", "Gi23"))
        second = (("sw2", "Gi24"), ("sw3", "Gi10"))
        self.assertEqual(
            Network((*first, "air"), (*second, "air")).infer(), {first: True, second: True}
        )

    def test_three_buildings_on_one_access_point_are_named_but_not_sure(self):
        hub, one, two = ("sw1", "Gi10"), ("sw2", "Gi24"), ("sw3", "Gi24")
        found = Network((hub, one, "air"), (hub, two, "air")).infer()
        self.assertEqual(
            {pair: found.get(pair) for pair in ((hub, one), (hub, two))},
            {(hub, one): False, (hub, two): False},
        )

    def test_ordinary_access_points_are_no_bridge(self):
        network = Network((("sw1", "Gi48"), ("sw2", "Gi48"), "cable"))
        network.access_points = {("sw1", "Gi10"), ("sw2", "Gi10")}
        for port, mac in (("Gi10", "00:00:00:00:01:01"), ("Gi10", "00:00:00:00:01:02")):
            network.learn("sw1", mac, port)
        self.assertEqual(network.infer(), {})


if __name__ == "__main__":
    unittest.main()
