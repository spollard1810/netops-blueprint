import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import yaml

from lab.swis import simulator
from netops import change, config_diff, portmap, provision, solarwinds
from netops_inventory import intake, source, swis
from netops_inventory.model import inventory, load

ROOT = Path("examples")
DEVICES = inventory(ROOT / "inventory.yml")
LIB = Path("catalog")
ORDER, MODEL = provision.read(ROOT / "CHG-4100.yml", DEVICES, LIB)
AUTHORITY = {"netbox": "https://netbox.invalid", "netbox_id": 14, "tag": "solarwinds-approved"}


class Enrollment(unittest.TestCase):
    def test_https_swis_roundtrip_and_partial_failure(self):
        with (
            simulator() as (state, lab),
            patch.dict(os.environ, lab),
            patch("netops.provision.admission", return_value=AUTHORITY),
        ):

            def execute(order, digest=None):
                return solarwinds.enroll(order, MODEL, DEVICES, digest)

            self.assertEqual(len(swis.approved_nodes(DEVICES)), 13)
            with self.assertRaisesRegex(ValueError, "admission ID"):
                solarwinds.enroll(ORDER, MODEL, DEVICES, None, expected_device_id=999)
            plan = execute(ORDER)
            self.assertEqual(plan["plan"]["create"]["SNMPVersion"], 3)
            with self.assertRaises(ValueError):
                execute(ORDER, "a" * 64)
            self.assertEqual(len(state.nodes), 13)
            state.fail_on = "Create/Orion.Pollers"
            with self.assertRaisesRegex(RuntimeError, "503"):
                execute(ORDER, plan["sha256"])
            self.assertEqual(len(state.settings), 1)
            state.fail_on = None
            with self.assertRaisesRegex(ValueError, "NodeID pin"):
                execute(ORDER, plan["sha256"])
            pinned = replace(ORDER, node_id=14)
            retry = execute(pinned)
            self.assertIsNone(retry["plan"]["create"])
            self.assertIsNone(retry["plan"]["bind"])
            report = execute(pinned, retry["sha256"])
            self.assertEqual(report["inventory_proposal"]["source_id"], "14")
            self.assertEqual(len(state.pollers), 4)
            self.assertEqual(execute(pinned, execute(pinned)["sha256"])["status"], "already converged")
            submitted = replace(ORDER.device, source_id="14")
            self.assertEqual(
                source.proposal([submitted], swis.approved_nodes([submitted]))[0]["address"],
                submitted.address,
            )
            self.assertEqual(
                intake.assess(swis.snapshot(), [*DEVICES, submitted])["candidates"][-1]["review"],
                "known-mapping",
            )
            state.pollers[0]["Enabled"] = False
            with self.assertRaisesRegex(ValueError, "disabled"):
                execute(pinned)
            state.settings[0]["SettingValue"] = "9"
            with self.assertRaisesRegex(ValueError, "binding"):
                execute(pinned)
            state.nodes[-1]["IPAddress"] = "192.0.2.66"
            with self.assertRaisesRegex(ValueError, "identity"):
                execute(pinned)
            self.assertEqual(len(state.nodes), 14)

    def test_icmp_and_engine_conflicts(self):
        with (
            simulator() as (state, lab),
            patch.dict(os.environ, lab),
            patch("netops.provision.admission", return_value=AUTHORITY),
        ):
            for key in ["engine_id", "credential_id", "node_id"]:
                with self.assertRaises(ValueError):
                    solarwinds.enroll(replace(ORDER, **{key: 999}), MODEL, DEVICES, None)
            order = replace(ORDER, credential_id=None)
            plan = solarwinds.enroll(order, MODEL, DEVICES, None)
            solarwinds.enroll(order, MODEL, DEVICES, plan["sha256"])
            self.assertEqual(state.nodes[-1]["ObjectSubType"], "ICMP")
            self.assertEqual(len(state.pollers), 2)
            self.assertFalse(state.settings)

    def test_registration_stops_if_prerequisites_change_after_review(self):
        plan = {"model": 1, "actions": [{"method": "POST", "path": "dcim/devices"}]}
        with (
            patch("netops.provision.registration", side_effect=[plan, plan | {"model": 2}]),
            patch("netops.provision.netbox.NetBox") as client,
            self.assertRaisesRegex(ValueError, "changed after approval"),
        ):
            provision.register(ORDER, MODEL, change.digest(plan))
        self.assertTrue(all(not call.args for call in client.call_args_list))

    def test_no_unmapped_operational_devices(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CHG-4100.yml"
            spec = load(ROOT / path.name)
            path.write_text(yaml.safe_dump([dict(spec["device"], source_id=None)]))
            with self.assertRaisesRegex(ValueError, "pending"):
                inventory(path)
            spec["device"]["address"] = DEVICES[0].address
            path.write_text(yaml.safe_dump(spec))
            with self.assertRaisesRegex(ValueError, "ownership"):
                provision.read(path, DEVICES, LIB)

    @patch("netops.provision.admission", return_value=AUTHORITY)
    @patch("netops.collectors.connect")
    @patch("netops.backup.save")
    def test_switch_requires_readback_and_verified_before(self, save, connect, admission):
        session = connect.return_value.__enter__.return_value
        version = "Arista DCS-7050SX3-48YC8-F\nSerial number: LAB1013\nSoftware image version: 4.32.2F"

        def read(*names):
            session.send_command.side_effect = [s for n in names for s in [version, f"hostname {n}\n"]]

        old, new = ORDER.previous_hostname, ORDER.device.name
        read(old)
        approval = provision.identity(ORDER, MODEL, LIB, None)["sha256"]
        read(old, "other")
        with self.assertRaises(ValueError):
            provision.identity(ORDER, MODEL, LIB, approval)
        session.send_config_set.assert_not_called()
        save.return_value = "b" * 40
        read(old, old, new)
        result = provision.identity(ORDER, MODEL, LIB, approval)
        self.assertEqual(result["backup"], save.return_value)
        self.assertEqual(session.send_config_set.call_args.args[0], ["hostname leaf-03"])
        read(new)
        self.assertFalse(provision.identity(ORDER, MODEL, LIB, None)["plan"]["commands"])
        read(old, old, old)
        with self.assertRaisesRegex(RuntimeError, "verification"):
            provision.identity(ORDER, MODEL, LIB, approval)

    def test_structured_diff(self):
        self.assertEqual(
            config_diff._lines("ion", b'{"a":2,"b":1}'),
            config_diff._lines("ion", json.dumps({"b": 1, "a": 2}).encode()),
        )
        self.assertNotEqual(
            config_diff._lines("panos", b"<config><a/></config>"),
            config_diff._lines("panos", b"<config><b/></config>"),
        )


class Ports(unittest.TestCase):
    def test_freshness_and_mac_move(self):
        pin = portmap.scope(ROOT / "ports/lab.yml", DEVICES)["switches"]["leaf-01"]
        now = datetime.now(UTC)
        rows = [
            dict(
                serial=pin["serial"],
                polled=now,
                port=port,
                remote_ip=None,
                mac=None,
                vlan="10",
                seen=now,
            )
            for port in pin["ports"]
        ]
        key = "02:00:00:00:00:01"
        rows[0]["mac"] = key
        rows.append(dict(rows[0], vlan="20"))
        result = portmap.bindings(pin, rows, now)[1]
        self.assertEqual(result["Ethernet1"], f"{key} / VLAN 10\n{key} / VLAN 20")
        rows.pop()
        rows[0]["seen"] = now - timedelta(days=1)
        rows[1]["mac"] = key
        result = portmap.bindings(pin, rows, now)[1]
        self.assertIsNone(result["Ethernet1"])
        self.assertIn(key, result["Ethernet4"])
        for bad in (
            rows[:1],
            [dict(r, remote_ip="192.0.2.9") for r in rows],
            [dict(r, serial="other") for r in rows],
            [dict(r, polled=now - timedelta(days=1)) for r in rows],
        ):
            with self.assertRaises(ValueError):
                portmap.bindings(pin, bad, now)
