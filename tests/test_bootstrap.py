import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from test_intent import reviewed_window

from connectors.solarwinds import connector as swis
from netops import bootstrap, camera_sync, collectors, refresh
from netops_inventory import cameras, netdisco
from netops_inventory.model import Device, inventory, load

EX = Path("examples")
DEV = inventory(EX / "inventory.yml")
LIB = Path("catalog")
SW = DEV[7]
FACTS = load(EX / "facts.json")
BASE = b"""hostname access-02
archive
 path flash:netops-archive
snmp-server host 198.51.100.40 version 3 priv netops_events mac-notification
interface GigabitEthernet1/0/2
 switchport mode access
!
"""
AFTER = BASE.replace(
    b"interface ",
    b"snmp-server enable traps mac-notification change\nmac address-table notification change\ninterface ",
).replace(
    b"!\n", b" snmp trap mac-notification change added\n snmp trap mac-notification change removed\n!\n"
)


class Brownfield(unittest.TestCase):
    def setUp(self):
        self.policy, self.devices = bootstrap.site(DEV, EX / "bootstrap.yml")
        self.pin = self.policy["switches"][SW.name]

    def test_rehearsal_and_boundaries(self):
        assessment = bootstrap.assessment(self.policy, self.devices, FACTS, LIB)
        self.assertEqual(
            [r["device"] for r in assessment if r["action"] == "excluded"],
            ["fw-01", "wan-01", "wan-02"],
        )
        self.assertEqual(sum(r["action"] == "notification-candidate" for r in assessment), 6)
        with self.assertRaisesRegex(ValueError, "rehearsal"):
            bootstrap.execute(self.policy, self.devices, LIB, SW.name, None)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lab.yml"
            for update in [
                {"ports": ["GigabitEthernet1/0/24"]},
                {"wave": 1},
                {"ports": ["Gi1/0/1;test"]},
                {"serial": "LAB1000"},
            ]:
                policy = load(EX / "bootstrap.yml")
                policy["switches"][SW.name].update(update)
                path.write_text(yaml.safe_dump(policy))
                with self.subTest(update=update), self.assertRaises(ValueError):
                    bootstrap.site(DEV, path)
            policy = load(EX / "bootstrap.yml")
            policy["switches"]["fw-01"] = {"ports": [], "wave": 0, "serial": "x", "version": "1"}
            path.write_text(yaml.safe_dump(policy))
            with self.assertRaisesRegex(ValueError, "not a switch"):
                bootstrap.site(DEV, path)

    def test_legacy_and_cx_templates(self):
        legacy = Device("old-01", "192.0.2.201", "ios", "lab", "access", "Catalyst 2960-24PC-L", "201")
        facts = collectors.switch_facts(
            "ios",
            "Cisco IOS Software, C2960 Software (C2960-LANBASEK9-M), Version 15.0(2)SE11, RELEASE SOFTWARE\nModel number : WS-C2960-24PC-L\nSystem serial number : LAB2960",
        )
        pin = {"serial": "LAB2960", "version": "15.0(2)SE11", "ports": ["FastEthernet0/1"]}
        bootstrap.check_identity(legacy, pin, facts, LIB)
        commands = bootstrap.commands(
            legacy, pin, BASE.replace(b"GigabitEthernet1/0/2", b"FastEthernet0/1"), self.policy
        )
        self.assertIn("interface FastEthernet0/1", commands)
        cx = self.devices["edge-01"]
        base = b"hostname edge-01\nsnmp-server host 198.51.100.40 trap version v3 user netops_events\ninterface 1/1/1\n    vlan access 20\n"
        result = bootstrap.commands(cx, self.policy["switches"]["edge-01"], base, self.policy)
        self.assertEqual(
            result,
            [
                "snmp-server trap mac-notify",
                "interface 1/1/1",
                "mac-notify traps learned",
                "mac-notify traps removed",
                "exit",
            ],
        )
        done = (
            base.replace(b"interface ", b"snmp-server trap mac-notify\ninterface ")
            + b"    mac-notify traps learned removed\n"
        )
        self.assertFalse(bootstrap.commands(cx, self.policy["switches"]["edge-01"], done, self.policy))
        for bad in [
            BASE.replace(b"mode access", b"mode trunk"),
            BASE.replace(b"netops_events", b"other"),
            BASE + b"interface GigabitEthernet1/0/22\n snmp trap mac-notification change added\n",
            BASE + b"snmp-server host 192.0.2.33 version 3 priv other\n",
        ]:
            with self.assertRaises(ValueError):
                bootstrap.commands(SW, self.pin, bad, self.policy)

    @staticmethod
    def raw(**configs):
        def info(name):
            f = FACTS[name]
            return (
                f"Cisco IOS XE Software, Version {f['version']}\n"
                f"Model Number : {f['model']}\nSystem Serial Number : {f['serial']}"
            )

        return {
            name: {"info": info(name), "config": config.decode().replace("access-02", name) + "end\n"}
            for name, config in configs.items()
        }

    @patch("netops.bootstrap._health")
    @patch("netops.backup.save", return_value="backup-id")
    def test_approved_delta_and_drift(self, save, health):
        policy = dict(self.policy, mode="live", switches={SW.name: self.pin}, bridges=[])
        window = reviewed_window(self, SW.name, self.pin["serial"])

        def gate(config, approval=None, **kwargs):
            return bootstrap.execute(
                policy, self.devices, LIB, SW.name, self.raw(**{SW.name: config}), approval, **kwargs
            )

        first = bootstrap.execute(policy, self.devices, LIB, SW.name, None)
        self.assertEqual(first["ticket"], "CHG-3100")
        self.assertEqual(first["target"]["network_os"], "cisco.ios.ios")
        self.assertEqual(first["target"]["observe"]["config"], "show running-config")
        self.assertEqual(first["peers"], [])
        plan = gate(BASE)
        self.assertEqual(
            plan["write"]["changes"],
            [
                {
                    "parents": [],
                    "lines": [
                        "snmp-server enable traps mac-notification change",
                        "mac address-table notification change",
                    ],
                },
                {
                    "parents": ["interface GigabitEthernet1/0/2"],
                    "lines": [
                        "snmp trap mac-notification change added",
                        "snmp trap mac-notification change removed",
                    ],
                },
            ],
        )
        self.assertEqual((plan["write"]["minutes"], plan["know"]), (5, []))
        self.assertIn("no mac address-table notification change", plan["rollback"])
        self.assertEqual(plan["plan"]["window"]["ticket"], "CHG-1")
        self.assertEqual(plan["plan"]["revision"], "b" * 40)
        self.assertEqual(plan["plan"]["reviewed"]["policy"]["ticket"], "CHG-3100")
        with self.assertRaisesRegex(ValueError, "for CHG-3100, not CHG-1"):
            gate(BASE, ticket="CHG-1")
        with self.assertRaisesRegex(ValueError, "no configuration archive"):
            gate(BASE.replace(b"archive\n path flash:netops-archive\n", b""))
        moving = b"ntp clock-period 17179869\n"
        self.assertEqual(gate(BASE + moving)["sha256"], plan["sha256"])
        digest = plan["sha256"]
        with self.assertRaises(ValueError):
            gate(BASE, "0" * 64)
        with self.assertRaises(ValueError):
            gate(BASE + b"! drift\nsnmp-server host 192.0.2.33 version 3 priv other\n", digest)
        row = window.read_text(encoding="utf-8")
        window.write_text(row.replace("9999-01-01", "2000-01-02"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "outside change window"):
            gate(BASE, gate(BASE)["sha256"])
        window.write_text(row, encoding="utf-8")
        save.assert_not_called()
        self.assertEqual(gate(BASE, digest)["backup"], "backup-id")
        self.assertEqual(
            save.call_args.args[1].decode(), self.raw(**{SW.name: BASE})[SW.name]["config"]
        )
        self.assertEqual(save.call_args.kwargs["facts"].serial, self.pin["serial"], "for the receipt")
        done = gate(AFTER)
        self.assertTrue(done["converged"])
        self.assertEqual(done["write"]["changes"], [])
        self.assertTrue(gate(AFTER, done["sha256"])["converged"])
        self.assertEqual(save.call_count, 1)
        self.assertEqual(gate(AFTER, verify=True)["status"], "verified running config")
        with self.assertRaisesRegex(ValueError, "verification"):
            gate(BASE, verify=True)
        wrong = self.raw(**{SW.name: BASE})
        wrong[SW.name]["info"] = wrong[SW.name]["info"].replace("LAB1007", "LAB0000")
        with self.assertRaisesRegex(ValueError, "identity"):
            bootstrap.execute(policy, self.devices, LIB, SW.name, wrong, digest)

    @patch("netops.bootstrap._health")
    def test_follow_on_waves_need_converged_peers(self, health):
        reviewed_window(
            self, "access-01", "LAB1000"
        )  # not the installation's own, which may name a switch like this
        policy = dict(
            self.policy,
            mode="live",
            switches={name: self.policy["switches"][name] for name in ("access-01", SW.name)},
        )
        found = bootstrap.execute(policy, self.devices, LIB, "access-01", None)
        self.assertEqual([peer["name"] for peer in found["peers"]], [SW.name])
        self.assertEqual(found["peers"][0]["observe"]["config"], "show running-config")
        observed = self.raw(**{"access-01": BASE.replace(b"1/0/2", b"1/0/1"), SW.name: BASE})
        port = next(iter(policy["switches"][SW.name]["ports"]))
        with self.assertRaisesRegex(ValueError, rf"earlier wave.* missing on {port}\..*by review"):
            bootstrap.execute(policy, self.devices, LIB, "access-01", observed)
        observed |= self.raw(**{SW.name: AFTER})
        found = bootstrap.execute(policy, self.devices, LIB, "access-01", observed)
        self.assertFalse(found["converged"])
        with self.assertRaises(KeyError):
            bootstrap.execute(
                policy, self.devices, LIB, "access-01", {"access-01": observed["access-01"]}
            )
        with self.assertRaisesRegex(ValueError, "wave plan"):
            bootstrap.execute(policy, self.devices, LIB, "leaf-01", None)

    @patch.dict(
        os.environ,
        NETDISCO_URL="https://netdisco.invalid",
        NETDISCO_USER="queue",
        NETDISCO_PASSWORD="fixture",
        clear=True,
    )
    @patch("netops.refresh.source.request")
    @patch("netops.refresh.observed")
    def test_refresh_waits_its_turn(self, observed, request):
        def reply(value):
            return SimpleNamespace(json=lambda: value)

        def run():
            return refresh.enqueue(SW)["status"]

        observed.return_value = 59
        self.assertEqual(run(), "recent")
        request.assert_not_called()
        observed.return_value = 120
        login = reply({"api_key": "short-lived"})
        recent = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        old = "2020-01-01 00:00:00"
        running = {"status": "queued", "backend": "gone", "entered_stamp": old, "username": None}
        request.side_effect = [
            login,
            reply([{"status": "queued", "backend": "nd-backend"}]),
            login,
            reply([{"status": "done", "entered_stamp": recent}]),
            login,
            reply([{"status": "queued", "entered_stamp": recent, "username": "netops"}]),
            login,
            reply([{"status": "queued", "backend": None, "entered_stamp": old, "username": "netops"}]),
            reply({"success": True}),
            login,  # of the round that has just begun
            reply([{"status": "queued", "backend": None, "entered_stamp": recent, "username": None}]),
            reply({"success": True}),
            login,  # had by a container that is gone
            reply([running | {"started_stamp": old}]),
            reply({"success": True}),
            login,
            reply([running | {"started_stamp": recent}]),
            login,
            reply([]),
            reply({"success": True}),
        ]
        self.assertEqual(
            [run() for _ in range(8)],
            ["pending", "cooldown", "cooldown", "queued", "queued", "queued", "pending", "queued"],
        )
        self.assertEqual(
            request.call_args.kwargs["json"], [{"device": SW.address, "action": "macsuck"}]
        )
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "short-lived")

    @patch("netops.refresh.time.sleep")
    @patch("netops.refresh.enqueue")
    @patch("netops.refresh.observed")
    def test_refresh_now_waits_for_the_new_read(self, observed, enqueue, sleep):
        enqueue.return_value = {"status": "queued", "last_success_age_s": 300}
        observed.side_effect = [303, 306, 2]
        result = refresh.now(SW)
        self.assertEqual((result["status"], result["last_success_age_s"]), ("done", 2))
        observed.side_effect = None
        observed.return_value = 400
        with self.assertRaises(RuntimeError):
            refresh.now(SW, timeout=-1)
        enqueue.return_value = {"status": "recent", "last_success_age_s": 10}
        self.assertEqual(refresh.now(SW)["status"], "recent")

    @patch.dict(
        os.environ,
        NETDISCO_URL="https://netdisco.invalid",
        NETDISCO_USER="queue",
        NETDISCO_PASSWORD="fixture",
    )
    @patch("netops.refresh.source.request", autospec=True)
    @patch("netops.refresh.netdisco.addresses", autospec=True)
    def test_discover_asks_only_for_devices_netdisco_does_not_know(self, addresses, request):
        new, *known = DEV[:4]
        # Netdisco polls one of them under another of its addresses; NetBox has its management address.
        rows = {device.address: {device.address} for device in known[1:]}
        rows["198.51.100.4"] = {"198.51.100.4", known[0].address}
        addresses.return_value = rows | {"192.0.2.200": {"192.0.2.200"}}
        request.side_effect = [
            SimpleNamespace(json=lambda: {"api_key": "short-lived"}),
            SimpleNamespace(json=lambda: {"success": True}),
        ]
        result = refresh.discover(DEV[:4])
        self.assertEqual(
            request.call_args.kwargs["json"], [{"device": new.address, "action": "discover"}]
        )
        self.assertEqual(
            (result["requested"], result["in_netdisco_only"]), ([new.name], ["192.0.2.200"])
        )
        request.reset_mock()
        addresses.return_value = rows
        self.assertEqual(refresh.discover(known)["requested"], [])
        request.assert_not_called()

    @patch.dict(os.environ, NETDISCO_URL="https://netdisco.invalid")
    @patch("netops.refresh._login", return_value={})
    @patch("netops.refresh.source.request")
    @patch("netops.refresh.netdisco.addresses", return_value={})
    def test_unresponsive_devices_cannot_starve_discovery(self, addresses, request, login):
        request.return_value.json.return_value = {"success": True}
        devices = DEV[:4]
        with patch("netops.refresh.time.time", side_effect=[0, 900]):
            first = refresh.discover(devices, limit=3)
            second = refresh.discover(reversed(devices), limit=3)
        self.assertEqual(set(first["requested"] + second["requested"]), {d.name for d in devices})
        self.assertEqual((first["next_run"], second["next_run"]), (1, 3))

    def test_missing_discovery_or_wrong_serial(self):
        for result in (
            [],
            [{"serial": "wrong", "age": 100}],
            [{"serial": self.pin["serial"], "age": None}],
        ):
            with (
                patch("netops.refresh.netdisco._query", return_value=result),
                self.assertRaises(ValueError),
            ):
                refresh.observed(SW, self.pin["serial"])

    def test_observation_only_wireless_and_far_side(self):
        wireless = inventory(EX / "wireless.yml")
        for device in wireless:
            self.assertFalse(collectors.switch(device))
        devices = DEV + wireless
        now = datetime.now(UTC)
        sample = load(EX / "observations.yml")
        base = dict(sample["nodes"][0], seen=now)
        sample["nodes"] = [
            dict(base, switch=DEV[0].address, port="Gi1/0/24"),
            dict(base, switch=SW.address, port="GigabitEthernet1/0/24"),
            dict(base, switch=SW.address, port="Gi1/0/2", seen=now - timedelta(seconds=1)),
        ]
        rows = [{"mac": base["mac"], "issues": [], "expected": None}]

        def locate():
            return cameras.correlate(devices, rows, sample)[0]

        self.assertEqual(locate()["last"]["port"], "Gi1/0/2")
        sample["nodes"].pop()
        self.assertIsNone(locate()["last"])
        self.assertIn("transit observation only", locate()["issues"])
        sample["nodes"].append(dict(base, switch=wireless[0].address, port="ap1-radio1"))
        row = locate()
        self.assertEqual(row["last"]["attachment"], "wireless")
        self.assertFalse(netdisco.port_power([row], devices, sample))
        row.update(
            name="nvr.Dock", external_id="1", address="192.0.2.200", serial="s1", match="Reviewed"
        )
        fields = camera_sync.changes(
            [row], {}, dict(netbox_id=2, camera_type_id=3, camera_role_id=4), {"lab": 1}
        )["create"][0]["custom_fields"]
        self.assertEqual(fields["cam_wireless"], "wlc-01 / ap1-radio1")
        self.assertIsNone(fields["cam_port"])

    @patch.dict(os.environ, SWIS_URL="https://swis.invalid", SWIS_USER="lab", SWIS_PASSWORD="lab")
    @patch("connectors.solarwinds.connector.request")
    def test_complete_swis_pages(self, request):
        def reply(rows):
            return SimpleNamespace(json=lambda: {"results": rows})

        rows = load(EX.parent / "connectors/solarwinds/sample.json")
        total = reply([{"Total": len(rows)}])
        request.side_effect = [total, reply(rows[:5]), reply(rows[5:]), total]
        self.assertEqual(swis.collect_nodes(swis.Client().query), rows)
        self.assertEqual(request.call_args_list[2].kwargs["json"]["parameters"]["cursor"], 5)
        request.side_effect = [total, reply(rows[:5]), reply([])]
        with self.assertRaises(ValueError):
            swis.collect_nodes(swis.Client().query)
