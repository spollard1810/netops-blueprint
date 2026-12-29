import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import yaml
from test_intent import reviewed_window

from lab.swis import simulator
from netops import change, provision, solarwinds
from netops_inventory.model import Facts, inventory, load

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

    def test_a_ticket_cannot_take_over_a_listed_address(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CHG-4100.yml"
            spec = load(ROOT / path.name)
            spec["device"]["address"] = DEVICES[0].address
            path.write_text(yaml.safe_dump(spec))
            with self.assertRaisesRegex(ValueError, "ownership"):
                provision.read(path, DEVICES, LIB)

    @patch("netops.provision.admission", return_value=AUTHORITY)
    @patch("netops.backup.save")
    def test_hostname_gate_archive_and_readback(self, save, admission):
        version = "Arista DCS-7050SX3-48YC8-F\nSerial number: LAB1013\nSoftware image version: 4.32.2F"

        def raw(name, info=version):
            return {"info": info, "config": f"hostname {name}\nend\n"}

        def gate(observed, digest=None, **kwargs):
            return provision.identity(ORDER, MODEL, LIB, digest, observed, **kwargs)

        window = reviewed_window(self, ORDER.device.name, ORDER.serial)
        old, new = ORDER.previous_hostname, ORDER.device.name
        self.assertEqual(gate(None)["target"]["network_os"], "arista.eos.eos")
        plan = gate(raw(old))
        self.assertEqual(plan["write"]["commands"], ["hostname leaf-03"])
        self.assertEqual((plan["rollback"], plan["write"]["minutes"]), (f"hostname {old}\n", 5))
        self.assertEqual(plan["plan"]["window"]["ticket"], "CHG-1")
        self.assertEqual(plan["plan"]["revision"], "b" * 40)
        self.assertEqual(plan["plan"]["reviewed"]["request"]["ticket"], ORDER.ticket)
        self.assertFalse(plan["converged"])
        approval = plan["sha256"]
        for bad in (raw("other"), raw(old, version.replace("LAB1013", "LAB0000"))):
            with self.assertRaises(ValueError):
                gate(bad, approval)
        with self.assertRaises(ValueError):
            gate(raw(old), "0" * 64)
        row = window.read_text(encoding="utf-8")
        window.write_text("[]\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no reviewed change window"):
            gate(raw(old), gate(raw(old))["sha256"])
        window.write_text(row, encoding="utf-8")
        save.assert_not_called()
        save.return_value = "b" * 40
        result = gate(raw(old), approval)
        self.assertEqual(result["backup"], save.return_value)
        self.assertEqual(save.call_args.args[1].decode(), raw(old)["config"])
        self.assertEqual(save.call_args.kwargs["facts"].serial, ORDER.serial, "for the receipt")
        admission.side_effect = [AUTHORITY, {**AUTHORITY, "netbox_id": 15}]
        with self.assertRaisesRegex(ValueError, "changed during backup"):
            gate(raw(old), approval)
        admission.side_effect = None
        save.reset_mock()
        done = gate(raw(new))
        self.assertTrue(done["converged"])
        self.assertEqual(done["write"]["commands"], [])
        self.assertTrue(gate(raw(new), done["sha256"])["converged"])
        save.assert_not_called()
        self.assertEqual(gate(raw(new), verify=True)["status"], "verified running config")
        with self.assertRaisesRegex(ValueError, f"unexpected running hostname {old}"):
            gate(raw(old), verify=True)

    @patch("netops.provision.admission", return_value=AUTHORITY)
    def test_a_switch_that_cannot_undo_a_new_name_says_so(self, admission):
        nexus = replace(ORDER, device=replace(ORDER.device, platform="nxos"))
        info = "Cisco Nexus Operating System (NX-OS) Software\n  NXOS: version 10.3(4a)\n"
        chassis = 'NAME: "Chassis", DESCR: "x"\nPID: DCS-7050SX3-48YC8-F , VID: V01 , SN: LAB1013\n'
        raw = {
            "info": info,
            "hardware": chassis,
            "config": f"hostname {ORDER.previous_hostname}\nend\n",
        }
        with patch("netops.provision.definition"):
            plan = provision.identity(nexus, MODEL, LIB, None, raw)
        self.assertIn("cannot undo a change by itself", plan["know"][0])
        self.assertNotIn("minutes", plan["write"])
        catalyst = replace(ORDER, device=replace(ORDER.device, platform="ios"))
        facts = Facts("DCS-7050SX3-48YC8-F", ORDER.serial, "17.12.04")
        with (
            patch("netops.provision.definition"),
            patch("netops.collectors.switch_facts", return_value=facts),
            self.assertRaisesRegex(ValueError, "no configuration archive"),
        ):
            provision.identity(catalyst, MODEL, LIB, None, raw)
        with self.assertRaisesRegex(ValueError, "by hand"):
            aruba = replace(ORDER, device=replace(ORDER.device, platform="aos"))
            provision.identity(aruba, MODEL, LIB, None, None)
