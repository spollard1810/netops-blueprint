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


class Certainty(unittest.TestCase):
    def places(self, *rows, doubtful=frozenset()):
        return endpoints.locate(rows, set(), set(), doubtful)[CAM].get("places")

    def test_two_ports_at_the_same_time_are_a_conflict_in_any_order(self):
        rows = [sighting(CAM, "sw1", "Gi1", 9), sighting(CAM, "sw2", "Gi7", vlan=20)]
        for order in (rows, rows[::-1]):
            self.assertEqual(self.places(*order), {("sw1", "Gi1"): 10, ("sw2", "Gi7"): 20})

    def test_old_sightings_do_not_contest_but_simultaneous_vlans_do(self):
        self.assertIsNone(self.places(sighting(CAM, "sw1", "Gi1", 60), sighting(CAM, "sw2", "Gi7")))
        rows = [sighting(CAM, "sw1", "Gi1"), sighting(CAM, "sw1", "Gi1", vlan=20)]
        for order in (rows, rows[::-1]):
            found = endpoints.locate(order, set(), set())[CAM]
            self.assertEqual((endpoints.state(found, {"sw1"}), found["vlan"]), ("conflict", None))

    def test_indirect_shared_or_quiet_sightings_are_not_direct(self):
        row = sighting(CAM, "sw1", "Gi1")
        for rows, doubtful in (
            ([row], {("sw1", "Gi1")}),
            ([row, sighting(PC, "sw1", "Gi1")], set()),
            ([row | {"inferred": True}], set()),
        ):
            found = endpoints.locate(rows, set(), set(), doubtful)[CAM]
            self.assertEqual(endpoints.state(found, {"sw1"}), "inferred")
            self.assertEqual(endpoints.state(found, set()), "stale")

    def test_an_inferred_location_does_not_contest_a_normal_port(self):
        rows = [sighting(CAM, "sw1", "Gi1"), sighting(CAM, "sw2", "Gi24")]
        self.assertIsNone(self.places(*rows, doubtful={("sw2", "Gi24")}))
        self.assertEqual(len(self.places(*rows, doubtful={("sw1", "Gi1"), ("sw2", "Gi24")})), 2)
        crowd = [sighting(f"00:00:00:00:01:{i:02x}", "core", "Te9") for i in range(endpoints.CROWD)]
        self.assertIsNone(self.places(rows[0], sighting(CAM, "core", "Te9"), *crowd))

    def test_a_contested_mac_stays_on_its_stored_port_with_that_ports_vlan(self):
        rows = [sighting(CAM, "sw1", "Gi1", 1, vlan=30), sighting(CAM, "sw2", "Gi7")]
        known = {CAM: {"switch": "sw1", "port": "Gi1", "vlan": 10, "status": "active"}}
        located = endpoints.locate(rows, set(), set())
        endpoints.hold(known, located)
        found = located[CAM]
        self.assertEqual((found["switch"], found["port"], found["vlan"]), ("sw1", "Gi1", 30))
        result = endpoints.compare(known, located, {"sw1", "sw2"})
        self.assertEqual((result["moved"], result["changed"]), ([], [CAM]))

    def test_a_contested_mac_is_not_held_on_a_port_that_no_longer_has_it(self):
        rows = [sighting(CAM, "sw1", "Gi1"), sighting(CAM, "sw2", "Gi7")]
        known = {CAM: {"switch": "sw3", "port": "Gi3", "vlan": 10, "status": "active"}}
        located = endpoints.locate(rows, set(), set())
        endpoints.hold(known, located)
        self.assertEqual(endpoints.compare(known, located, {"sw1", "sw2", "sw3"})["moved"], [CAM])
        self.assertEqual(endpoints.state(located[CAM], {"sw1", "sw2"}), "conflict")


class Recovery(unittest.TestCase):
    """A switch stops being read, then the next sightings are not where the stored ones were."""

    def run_rules(self, rows, polled, status="stale", uplinks=frozenset(), doubtful=frozenset()):
        known = {CAM: {"switch": "sw1", "port": "Gi1", "vlan": 10, "status": status}}
        located = endpoints.locate(rows, uplinks, set(), doubtful)
        endpoints.hold(known, located)
        result = endpoints.compare(known, located, set(polled))
        changes = {kind: macs for kind, macs in result.items() if CAM in macs}
        found = located.get(CAM)
        place = found and (found["switch"], found["port"], endpoints.state(found, set(polled)))
        return list(changes), place

    def test_an_uplink_sighting_never_relocates_a_device_behind_a_silent_switch(self):
        uplinks = {("core", "Te1")}
        above = sighting(CAM, "core", "Te1")
        lost = self.run_rules([above], ["core"], status="active", uplinks=uplinks)
        self.assertEqual(lost, (["stale"], None))
        back = [above, sighting(CAM, "sw1", "Gi1")]
        recovered = self.run_rules(back, ["core", "sw1"], uplinks=uplinks)
        self.assertEqual(recovered, (["changed"], ("sw1", "Gi1", "active")))

    def test_a_live_port_beats_the_retained_row_of_a_silent_switch(self):
        rows = [sighting(CAM, "sw1", "Gi1", 60), sighting(CAM, "sw2", "Gi7")]
        found = self.run_rules(rows, ["sw2"], status="active")
        self.assertEqual(found, (["moved"], ("sw2", "Gi7", "active")))

    def test_recovery_into_a_conflict_is_no_move_until_the_old_port_stops_claiming_it(self):
        new = sighting(CAM, "sw2", "Gi7")
        found = self.run_rules([sighting(CAM, "sw1", "Gi1", 5), new], ["sw1", "sw2"])
        self.assertEqual(found, (["changed"], ("sw1", "Gi1", "conflict")))
        later = self.run_rules(
            [sighting(CAM, "sw1", "Gi1", 20), new], ["sw1", "sw2"], status="conflict"
        )
        self.assertEqual(later, (["moved"], ("sw2", "Gi7", "active")))

    def test_a_pc_that_moved_with_its_phone_comes_back_moved_but_not_certain(self):
        rows = [sighting(CAM, "sw2", "Gi7"), sighting(PC, "sw2", "Gi7")]
        found = self.run_rules(rows, ["sw1", "sw2"])
        self.assertEqual(found, (["moved"], ("sw2", "Gi7", "inferred")))

    def test_a_device_now_behind_an_access_point_stays_unknown_while_its_old_switch_is_silent(self):
        rows = [sighting(CAM, "sw1", "Gi1", 60), sighting(CAM, "sw2", "Gi24")]
        point = {("sw2", "Gi24")}
        silent = self.run_rules(rows, ["sw2"], doubtful=point)
        self.assertEqual(silent, ([], ("sw1", "Gi1", "stale")))
        # Read again, the old switch no longer has it.
        read = self.run_rules(rows[1:], ["sw1", "sw2"], doubtful=point)
        self.assertEqual(read, (["moved"], ("sw2", "Gi24", "inferred")))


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

    def test_a_conflict_on_a_switch_that_stops_answering_is_no_longer_current(self):
        known = self.known | {CAM: self.known[CAM] | {"status": "conflict"}}
        pc = sighting(PC, "sw2", "Gi2")
        self.assertEqual(self.compare(pc, polled=["sw2"], known=known), {"stale": [CAM]})
        rows = [sighting(CAM, "sw1", "Gi1"), pc]
        self.assertEqual(self.compare(*rows, known=known), {"changed": [CAM]})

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
