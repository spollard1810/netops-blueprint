import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from netops import cli, collectors, oxidized
from netops_inventory import netdisco
from netops_inventory.model import Facts, inventory, load

EX = Path("examples")
DEV = {d.name: d for d in inventory(EX / "inventory.yml")}
RAW = load(EX / "facts.json")
LIBRARY = Path("catalog")

# Synthetic Oxidized output: model comment header ("! " prefix), then the configuration.
OUTPUT = {
    "access-01": """! Cisco IOS XE Software, Version 17.12.4
! Image: Software: CAT9K_IOSXE, 17.12.4, RELEASE SOFTWARE (fc5)
!
! NAME: "c93xx Stack", DESCR: "c93xx Stack"
! PID: C9300-24T         , VID: V01  , SN: LAB1000
!
! NAME: "Switch 1", DESCR: "Cisco Catalyst 9300 24-port"
! PID: C9300-24T         , VID: V01  , SN: LAB1000
!
hostname access-01
!
! PID: FAKE , VID: V01  , SN: SPOOF
interface GigabitEthernet1/0/1
""",
    "core-01": """! Cisco Nexus Operating System (NX-OS) Software
! Software
!   BIOS: version 05.52
!   NXOS: version 10.3(4a)
!
! NAME: "Chassis",  DESCR: "Nexus9000 C93180YC-EX Chassis"
! PID: N9K-C93180YC-EX    ,  VID: V01 ,  SN: LAB1001
!
!Command: show running-config
hostname core-01
""",
    "edge-01": """! Product Name           : JL678A 6100 24G 4SFP+ Swch
! Chassis Serial Nbr     : LAB1002
! ArubaOS-CX Version     : FL.10.13.1000
!
!Version ArubaOS-CX FL.10.13.1000
hostname edge-01
""",
    "edge-02": """! Chassis: Aruba JL253A Switch
!
! Software revision : WC.16.11.0015
! Serial Number : LAB1003
;J9772A Configuration Editor
hostname "edge-02"
""",
    "leaf-01": """! Model                Description
! -------------------- -------------------------
! DCS-7050SX3-48YC8-F  Arista 7050SX3-48YC8
!
! HW Version  Serial Number  Mfg Date
! ----------- -------------- ----------
! 11.01       LAB1004        2020-01-01
!
! Command: show running-config
! device: leaf-01 (DCS-7050SX3-48YC8-F, EOS-4.32.2F)
!
hostname leaf-01
""",
}


def written(name, text, test):
    path = Path(tempfile.mkdtemp()) / name
    test.addCleanup(path.unlink)
    path.write_text(text, encoding="utf-8")
    return path


class TargetTests(unittest.TestCase):
    def test_only_reviewed_switch_platforms_in_oxidized_models(self):
        rows = [r.split(",") for r in oxidized.targets(list(DEV.values())).splitlines()]
        by_name = {r[0]: r for r in rows}
        for name, address, model in [
            ("access-01", "192.0.2.1", "ios"),
            ("core-01", "192.0.2.2", "nxos"),
            ("edge-01", "192.0.2.3", "aoscx"),
            ("edge-02", "192.0.2.4", "procurve"),
            ("leaf-01", "192.0.2.5", "eos"),
        ]:
            self.assertEqual(by_name[name], [name, address, model, "lab"])
        self.assertEqual(
            {r[0] for r in rows},
            {d.name for d in DEV.values() if d.platform in collectors.SWITCH_PLATFORMS},
        )
        self.assertEqual([r[0] for r in rows], sorted(by_name))
        self.assertLessEqual({r[1] for r in rows}, {d.address for d in DEV.values()})

    def test_excluded_platforms_and_roles(self):
        excluded = [d for d in DEV.values() if d.platform in {"panos", "ion", "aruba-wlc", "aruba-ap"}]
        self.assertTrue(excluded)
        text = oxidized.targets(list(DEV.values()))
        for d in excluded:
            self.assertNotIn(d.name, text)
        server_role = replace(DEV["access-01"], role="server")
        with self.assertRaises(ValueError):
            oxidized.targets([server_role, *excluded])

    def test_cli_emits_csv_from_inventory_file_only(self):
        args = cli.parser().parse_args(["--inventory", str(EX / "inventory.yml"), "oxidized-targets"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.run(args), 0)
        self.assertEqual(out.getvalue(), oxidized.targets(list(DEV.values())))


class IdentityTests(unittest.TestCase):
    def test_every_model_parses_to_expected_facts(self):
        for name, text in OUTPUT.items():
            with self.subTest(device=name):
                header, body = oxidized.split(text)
                self.assertIn("hostname", body)
                self.assertEqual(oxidized.parse(DEV[name].platform, header, body), Facts(**RAW[name]))

    def test_eos_serial_with_empty_hardware_version(self):
        # vEOS 4.23 `show inventory` as captured from the lab switch: no HW Version, serial in column 2.
        header = (
            "  Model                    Description\n"
            "  ------------------------ ----------------------------------------------------\n"
            "  vEOS                     vEOS\n\n"
            "  HW Version  Serial Number  Mfg Date   Epoch\n"
            "  ----------- -------------- ---------- -----\n"
            "              LABSW1000001\n"
        )
        body = "! device: lab-sw1 (vEOS, EOS-4.23.2.1F)\nhostname lab-sw1\n"
        self.assertEqual(
            oxidized.parse("eos", header, body), Facts("vEOS", "LABSW1000001", "4.23.2.1F")
        )
        with self.assertRaises(ValueError):
            oxidized.parse("eos", header.replace("LABSW1000001", ""), body)

    def test_config_body_cannot_spoof_identity(self):
        header, body = oxidized.split(OUTPUT["access-01"])
        self.assertNotIn("SPOOF", header)
        self.assertIn("SPOOF", body)

    def test_unparseable_or_ambiguous_identity_fails_closed(self):
        broken = {
            "access-01": OUTPUT["access-01"].replace("SN: LAB1000", "SN:"),
            "core-01": OUTPUT["core-01"].replace("NXOS: version 10.3(4a)", "NXOS: unknown"),
            "edge-01": OUTPUT["edge-01"].replace("Chassis Serial Nbr", "Serial"),
            "edge-02": OUTPUT["edge-02"].replace("LAB1003", "LAB1003\n! Serial Number : LAB9999"),
            "leaf-01": OUTPUT["leaf-01"].replace("EOS-4.32.2F", "EOS"),
        }
        for name, text in broken.items():
            with self.subTest(device=name):
                header, body = oxidized.split(text)
                with self.assertRaises(ValueError):
                    oxidized.parse(DEV[name].platform, header, body)

    @patch("netops.backup.save", return_value="rev")
    def test_store_archives_config_without_header(self, save):
        for name, text in OUTPUT.items():
            with self.subTest(device=name):
                save.reset_mock()
                path = written(name, text, self)
                self.assertEqual(oxidized.store(DEV[name], path, LIBRARY), "rev")
                device, config = save.call_args.args
                self.assertEqual(device, DEV[name])
                self.assertEqual(save.call_args.kwargs["facts"], Facts(**RAW[name]))
                self.assertIn(b"hostname", config)
                self.assertNotIn(b"LAB100", config.split(b"hostname")[0])

    @patch("netops.backup.save", side_effect=["rev1", "rev2", "rev3", "rev4"])
    def test_hourly_fetches_archive_only_changes_and_a_receipt_once_a_day(self, save):
        device, text = DEV["leaf-01"], OUTPUT["leaf-01"]
        with (
            tempfile.TemporaryDirectory() as state,
            patch.dict(os.environ, {"NETOPS_ARCHIVE_STATE": state}),
        ):
            self.assertEqual(oxidized.store(device, written(device.name, text, self), LIBRARY), "rev1")
            # Same config, same switch: no commit; the observed state keeps pointing at the last one.
            self.assertEqual(oxidized.store(device, written(device.name, text, self), LIBRARY), "rev1")
            changed = text.replace("hostname leaf-01", "hostname leaf-01\nntp server 192.0.2.99")
            self.assertEqual(
                oxidized.store(device, written(device.name, changed, self), LIBRARY), "rev2"
            )
            moved = replace(device, address="192.0.2.250")
            self.assertEqual(
                oxidized.store(moved, written(device.name, changed, self), LIBRARY), "rev3"
            )
            marker = Path(state, f"{device.name}.json")
            last = json.loads(marker.read_text(encoding="utf-8"))
            last["archived"] = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
            marker.write_text(json.dumps(last), encoding="utf-8")
            self.assertEqual(
                oxidized.store(moved, written(device.name, changed, self), LIBRARY), "rev4"
            )
        self.assertEqual(
            [call.kwargs["unchanged"] for call in save.call_args_list], [False, False, False, True]
        )

    @patch("netops.oxidized.sanitize", side_effect=lambda device, body: body)
    @patch("netops.observed.save")
    @patch("netops.backup.save", side_effect=["rev1", "rev2"])
    def test_readable_copies_are_written_once_per_change(self, archived, published, _):
        device, text = DEV["leaf-01"], OUTPUT["leaf-01"]
        with tempfile.TemporaryDirectory() as state:
            env = {"NETOPS_ARCHIVE_STATE": state, "OBSERVED_REMOTE": "x", "NETOPS_STANDARDS_DIR": state}
            with patch.dict(os.environ, env):

                def fetch(text):
                    oxidized.store(device, written(device.name, text, self), LIBRARY)
                    return published.call_count

                self.assertEqual([fetch(text), fetch(text)], [1, 1])
                Path(state, "platforms").mkdir()
                Path(state, "platforms/eos.yml").write_text("standard: {}")
                self.assertEqual([fetch(text), fetch(text)], [2, 2], "the standard changed")
                published.side_effect = OSError("Git is down")
                changed = text + "ntp server 192.0.2.99\n"
                for _ in range(2):  # tried again until it worked
                    with self.assertRaises(OSError):
                        fetch(changed)
                published.side_effect = None
                self.assertEqual(fetch(changed), 5)

    @patch("netops.backup.save")
    def test_store_commits_nothing_when_identity_fails(self, save):
        cases = {
            "unparseable": (DEV["access-01"], OUTPUT["access-01"].replace("C9300-24T", "", 2)),
            "another switch": (
                DEV["core-01"],
                OUTPUT["core-01"]
                .replace("N9K-C93180YC-EX", "N9K-OTHER")
                .replace("hostname core-01", "hostname core-02"),
            ),
            "rejected config": (
                DEV["core-01"],
                OUTPUT["core-01"].replace("hostname core-01", "% Invalid input"),
            ),
            "not a switch": (DEV["fw-01"], OUTPUT["core-01"]),
        }
        for label, (device, text) in cases.items():
            with self.subTest(case=label), self.assertRaises(ValueError):
                oxidized.store(device, written(device.name, text, self), LIBRARY)
        save.assert_not_called()


def discovery(**changes):
    now = datetime.now(UTC)
    row = {
        "model": "C9300-24T",
        "serial": "LAB1000",
        "os_ver": "17.12.4",
        "discovered": now - timedelta(hours=3),
        "ports": ["GigabitEthernet1/0/1", "GigabitEthernet1/0/2"],
    }
    return [{**row, **changes}]


class NetdiscoFactsTests(unittest.TestCase):
    @patch("netops_inventory.netdisco.query")
    def test_mapping(self, query):
        query.return_value = discovery()
        facts = collectors.collect(DEV["access-01"])
        self.assertEqual(
            facts,
            (
                Facts(
                    "C9300-24T", "LAB1000", "17.12.4", ("GigabitEthernet1/0/1", "GigabitEthernet1/0/2")
                ),
                None,
            ),
        )
        self.assertEqual(query.call_args.args[1][1], "192.0.2.1")

    @patch("netops_inventory.netdisco.query")
    def test_missing_stale_and_incomplete_are_errors(self, query):
        old = datetime.now(UTC) - timedelta(days=3)
        cases = {
            "missing": [],
            "duplicate": discovery() * 2,
            "never discovered": discovery(discovered=None),
            "stale": discovery(discovered=old),
            "future": discovery(discovered=datetime.now(UTC) + timedelta(hours=1)),
            "naive time": discovery(discovered=datetime.now()),
            "no serial": discovery(serial=None),
            "blank version": discovery(os_ver=" "),
            "no ports": discovery(ports=[]),
        }
        for label, rows in cases.items():
            query.return_value = rows
            with self.subTest(case=label), self.assertRaises(ValueError):
                collectors.collect(DEV["access-01"])

    @patch("netops_inventory.netdisco.query")
    def test_staleness_window_is_configurable(self, query):
        query.return_value = discovery(discovered=datetime.now(UTC) - timedelta(hours=30))
        with patch.dict(os.environ, {"NETDISCO_FACTS_MAX_AGE": "3600"}), self.assertRaises(ValueError):
            netdisco.device_facts(DEV["access-01"])
        with patch.dict(os.environ, {"NETDISCO_FACTS_MAX_AGE": "172800"}):
            self.assertEqual(netdisco.device_facts(DEV["access-01"]).serial, "LAB1000")

    @patch("netops_inventory.netdisco.query")
    def test_switch_archive_is_not_an_on_demand_ssh_read(self, query):
        with self.assertRaises(ValueError):
            collectors.collect(DEV["access-01"], backup=True)
        with self.assertRaises(ValueError):
            collectors.collect(replace(DEV["access-01"], role="server"))
        query.assert_not_called()


class UnknownModel(unittest.TestCase):
    """A model NetBox does not have right is still backed up, once its hostname proves the switch is the right one."""

    def store(self, hostname):
        device = replace(DEV["leaf-01"], model="Arista from SolarWinds")
        text = OUTPUT["leaf-01"].replace("hostname leaf-01", f"hostname {hostname}")
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("netops.oxidized.backup.save", return_value="rev"),
        ):
            return oxidized.store(device, written(device.name, text, self), LIBRARY)

    def test_right_and_wrong_hostname(self):
        self.assertEqual(self.store("leaf-01"), "rev")
        self.assertEqual(self.store("LEAF-01.example.net"), "rev")
        with self.assertRaisesRegex(ValueError, "another hostname"):
            self.store("leaf-02")


if __name__ == "__main__":
    unittest.main()
