import unittest
from datetime import UTC, datetime, timedelta

from netops_inventory import endpoints

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CAM = "00:40:8c:00:00:01"
PC = "00:50:56:00:00:02"


def sighting(mac, switch, port, minutes=0, **values):
    return {
        "mac": mac,
        "switch": switch,
        "port": port,
        "vlan": 10,
        "seen": NOW - timedelta(minutes=minutes),
        **values,
    }


class Notation(unittest.TestCase):
    def test_every_pasted_notation_is_the_same_mac(self):
        for text in (
            "00:40:8C:00:00:01",
            "00-40-8c-00-00-01",
            "0040.8c00.0001",
            "00408C000001",
            " 0040.8C00.0001 ",
        ):
            self.assertEqual(endpoints.normalize(text), CAM)
            self.assertIn(text.strip().lower(), endpoints.formats(CAM))

    def test_partial_or_wrong_input_is_not_a_mac(self):
        for text in ("", "00:40:8c", "00:40:8c:00:00:0g", "00:40:8c:00:00:01:02", None):
            self.assertIsNone(endpoints.normalize(text))


class Location(unittest.TestCase):
    def test_edge_port_wins_over_newer_uplink_sighting(self):
        rows = [sighting(CAM, "sw1", "Gi1", 5), sighting(CAM, "core", "Te1", 0)]
        found = endpoints.locate(rows, {("core", "Te1")}, set())
        self.assertEqual((found[CAM]["switch"], found[CAM]["port"]), ("sw1", "Gi1"))

    def test_only_on_uplinks_is_not_given_a_wrong_port(self):
        self.assertEqual(endpoints.locate([sighting(CAM, "core", "Te1")], {("core", "Te1")}, set()), {})

    def test_undeclared_uplink_loses_to_the_quiet_port(self):
        crowd = [sighting(f"00:00:00:00:01:{i:02x}", "zz-core", "Te9") for i in range(5)]
        rows = [sighting(CAM, "zz-core", "Te9"), sighting(CAM, "sw1", "Gi1"), *crowd]
        for order in (rows, rows[::-1]):
            self.assertEqual(endpoints.locate(order, set(), set())[CAM]["switch"], "sw1")

    def test_a_port_with_an_unknown_neighbor_is_used_only_when_nothing_better_is_known(self):
        """A camera announces itself like a switch does; behind a small unknown switch are other people's devices."""
        far, edge = sighting(CAM, "sw2", "Gi24", 0), sighting(CAM, "sw1", "Gi1", 9)
        doubtful = {("sw2", "Gi24")}
        self.assertEqual(endpoints.locate([far, edge], set(), set(), doubtful)[CAM]["switch"], "sw1")
        self.assertEqual(endpoints.locate([far], set(), set(), doubtful)[CAM]["port"], "Gi24")

    def test_newest_edge_port_wins_after_a_move(self):
        rows = [sighting(CAM, "sw1", "Gi1", 10), sighting(CAM, "sw2", "Gi7", 1)]
        self.assertEqual(endpoints.locate(rows, set(), set())[CAM]["switch"], "sw2")

    def test_switches_own_macs_are_not_endpoints(self):
        self.assertEqual(endpoints.locate([sighting(CAM, "sw1", "Gi1")], set(), {CAM}), {})


class Changes(unittest.TestCase):
    known = {
        CAM: {"switch": "sw1", "port": "Gi1", "vlan": 10, "status": "active"},
        PC: {"switch": "sw2", "port": "Gi2", "vlan": 10, "status": "active"},
    }

    def compare(self, *rows, polled=("sw1", "sw2"), known=None):
        located = {row["mac"]: row for row in rows}
        result = endpoints.compare(known or self.known, located, set(polled))
        return {kind: macs for kind, macs in result.items() if macs}

    def test_unchanged_network_changes_nothing(self):
        self.assertEqual(self.compare(sighting(CAM, "sw1", "Gi1"), sighting(PC, "sw2", "Gi2")), {})

    def test_new_and_moved(self):
        new = "00:00:00:00:00:99"
        result = self.compare(
            sighting(CAM, "sw2", "Gi9"), sighting(PC, "sw2", "Gi2"), sighting(new, "sw1", "Gi3")
        )
        self.assertEqual(result, {"new": [new], "moved": [CAM]})

    def test_unplugged_is_missing_only_if_its_switch_answered(self):
        self.assertEqual(self.compare(sighting(PC, "sw2", "Gi2")), {"missing": [CAM]})
        silent = self.compare(sighting(PC, "sw2", "Gi2"), polled=["sw2"])
        self.assertEqual(silent, {"stale": [CAM]})

    def test_nobody_claims_to_know_what_is_on_a_silent_switch(self):
        rows = [sighting(CAM, "sw1", "Gi1"), sighting(PC, "sw2", "Gi2")]
        self.assertEqual(self.compare(*rows, polled=["sw2"]), {"changed": [CAM]})
        stale = self.known | {CAM: self.known[CAM] | {"status": "stale"}}
        self.assertEqual(self.compare(*rows, polled=["sw2"], known=stale), {})
        self.assertEqual(self.compare(*rows, known=stale), {"changed": [CAM]})
        self.assertEqual(self.compare(rows[1], known=stale), {"missing": [CAM]})

    def test_missing_once_then_back_on_the_same_port(self):
        gone = self.known | {CAM: self.known[CAM] | {"status": "missing"}}
        self.assertEqual(self.compare(sighting(PC, "sw2", "Gi2"), known=gone), {})
        self.assertEqual(
            self.compare(sighting(CAM, "sw1", "Gi1"), sighting(PC, "sw2", "Gi2"), known=gone),
            {"changed": [CAM]},
        )

    def test_a_missing_address_or_name_is_not_a_change(self):
        stored = {
            CAM: self.known[CAM] | {"ip": "192.0.2.50", "hostname": ""},
            PC: self.known[PC] | {"ip": None, "hostname": "pc-2"},
        }
        rows = [
            sighting(CAM, "sw1", "Gi1", ip=None, hostname=None),
            sighting(PC, "sw2", "Gi2", ip=None, hostname=""),
        ]
        self.assertEqual(self.compare(*rows, known=stored), {})
        rows[0]["ip"] = "192.0.2.51"
        self.assertEqual(self.compare(*rows, known=stored), {"changed": [CAM]})

    def test_vlan_change_is_not_a_move(self):
        rows = [sighting(CAM, "sw1", "Gi1", vlan=20), sighting(PC, "sw2", "Gi2")]
        self.assertEqual(self.compare(*rows), {"changed": [CAM]})


if __name__ == "__main__":
    unittest.main()
