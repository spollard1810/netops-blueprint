import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from connectors.solarwinds import connector as swis
from connectors.solarwinds import intake
from netops import bootstrap, camera_sync, collectors, refresh, topology
from netops_inventory import cameras, netdisco
from netops_inventory.model import Device, inventory, load

EX = Path("examples")
DEV = inventory(EX / "inventory.yml")
LIB = Path("catalog")
SW = DEV[7]
FACTS = load(EX / "facts.json")
BASE = b"""hostname access-02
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
            name: {"info": info(name), "config": config.decode().replace("access-02", name)}
            for name, config in configs.items()
        }

    @patch("netops.bootstrap._health")
    @patch("netops.backup.save", return_value="backup-id")
    def test_approved_delta_and_drift(self, save, health):
        policy = dict(self.policy, mode="live", switches={SW.name: self.pin}, bridges=[])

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
            plan["write"],
            {
                "asset": SW.name,
                "ticket": "CHG-3100",
                "platform": "ios",
                "lines": [
                    "snmp-server enable traps mac-notification change",
                    "mac address-table notification change",
                ],
                "blocks": [
                    {
                        "parents": ["interface GigabitEthernet1/0/2"],
                        "lines": [
                            "snmp trap mac-notification change added",
                            "snmp trap mac-notification change removed",
                        ],
                    }
                ],
            },
        )
        digest = plan["sha256"]
        self.assertEqual(plan["config_sha256"], sha256(BASE).hexdigest())
        with self.assertRaises(ValueError):
            gate(BASE, "0" * 64)
        with self.assertRaises(ValueError):
            gate(BASE + b"! drift\nsnmp-server host 192.0.2.33 version 3 priv other\n", digest)
        save.assert_not_called()
        self.assertEqual(gate(BASE, digest)["backup"], "backup-id")
        self.assertEqual(save.call_args.args[1], BASE)
        done = gate(AFTER)
        self.assertTrue(done["converged"])
        self.assertEqual((done["write"]["lines"], done["write"]["blocks"]), ([], []))
        self.assertTrue(gate(AFTER, done["sha256"])["converged"])
        self.assertEqual(save.call_count, 1)
        self.assertEqual(gate(AFTER, verify=True)["status"], "verified running config")
        with self.assertRaisesRegex(RuntimeError, "verification"):
            gate(BASE, verify=True)
        wrong = self.raw(**{SW.name: BASE})
        wrong[SW.name]["info"] = wrong[SW.name]["info"].replace("LAB1007", "LAB0000")
        with self.assertRaisesRegex(ValueError, "identity"):
            bootstrap.execute(policy, self.devices, LIB, SW.name, wrong, digest)

    @patch("netops.bootstrap._health")
    def test_follow_on_waves_need_converged_peers(self, health):
        policy = dict(
            self.policy,
            mode="live",
            switches={name: self.policy["switches"][name] for name in ("access-01", SW.name)},
        )
        found = bootstrap.execute(policy, self.devices, LIB, "access-01", None)
        self.assertEqual([peer["name"] for peer in found["peers"]], [SW.name])
        self.assertEqual(found["peers"][0]["observe"]["config"], "show running-config")
        observed = self.raw(**{"access-01": BASE.replace(b"1/0/2", b"1/0/1"), SW.name: BASE})
        with self.assertRaisesRegex(ValueError, "earlier wave"):
            bootstrap.execute(policy, self.devices, LIB, "access-01", observed)
        observed[SW.name]["config"] = AFTER.decode().replace("access-02", SW.name)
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
    def test_refresh_cooldown_backpressure_and_action(self, observed, request):
        def reply(value):
            return SimpleNamespace(json=lambda: value)

        def run(reason="event"):
            return refresh.enqueue(SW, self.pin, reason)["status"]

        observed.return_value = 59
        self.assertEqual(run(), "recent")
        request.assert_not_called()
        observed.return_value = 120
        login = reply({"api_key": "short-lived"})
        room = reply({"queued": 0, "running": 1})
        recent = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        request.side_effect = [
            login,
            reply({"queued": 19, "running": 1}),
            login,
            room,
            reply([{"status": "queued"}]),
            login,
            room,
            reply([{"status": "done", "entered_stamp": recent}]),
            login,
            room,
            reply([]),
            reply({"success": True}),
        ]
        self.assertEqual([run() for _ in range(4)], ["deferred", "pending", "cooldown", "queued"])
        self.assertEqual(
            request.call_args.kwargs["json"], [{"device": SW.address, "action": "macsuck"}]
        )
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "short-lived")
        with self.assertRaises(ValueError):
            run("gateway")
        with self.assertRaises(ValueError):
            run("portcontrol")
        request.side_effect = [login, room, reply([]), reply({"success": True})]
        self.assertEqual(
            refresh.enqueue(DEV[1], self.policy["switches"]["core-01"], "gateway")["status"], "queued"
        )
        self.assertEqual(
            request.call_args.kwargs["json"], [{"device": DEV[1].address, "action": "arpnip"}]
        )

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
    @patch("netops.refresh.netdisco.query", autospec=True)
    def test_discover_asks_only_for_devices_netdisco_does_not_know(self, query, request):
        new, *known = DEV[:4]
        rows = [{"address": device.address} for device in known]
        gone = {"address": "192.0.2.200"}
        query.side_effect = [[*rows, gone], [*rows, gone]]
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
        query.side_effect = [rows, rows]
        self.assertEqual(refresh.discover(known)["requested"], [])
        request.assert_not_called()

    def test_missing_discovery_or_wrong_serial(self):
        for result in (
            [],
            [{"serial": "wrong", "age": 100}],
            [{"serial": self.pin["serial"], "age": None}],
        ):
            with (
                patch("netops.refresh.netdisco.query", return_value=result),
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
        with self.assertRaises(ValueError):
            topology.checked(
                devices, [{"a": ["access-01", "Gi1/0/24"], "b": ["access-02", "Gi1/0/24"]}]
            )

    @patch.dict(os.environ, SWIS_URL="https://swis.invalid", SWIS_USER="lab", SWIS_PASSWORD="lab")
    @patch("connectors.solarwinds.connector.request")
    def test_complete_swis_pages_and_conflicts(self, request):
        def reply(rows):
            return SimpleNamespace(json=lambda: {"results": rows})

        rows = load(EX.parent / "connectors/solarwinds/sample.json")
        total = reply([{"Total": len(rows)}])
        request.side_effect = [total, reply(rows[:5]), reply(rows[5:]), total]
        self.assertEqual(swis.snapshot(), rows)
        self.assertEqual(request.call_args_list[2].kwargs["json"]["parameters"]["cursor"], 5)
        request.side_effect = [total, reply(rows[:5]), reply([])]
        with self.assertRaises(ValueError):
            swis.snapshot()
        rows[0]["IPAddress"] = rows[1]["IPAddress"]
        rows[2]["IPAddress"] = "192.0.2.222"
        rows[3]["IPAddress"] = None
        rows[-1]["NodeID"] = 111
        self.assertEqual(intake.assess(rows, DEV)["candidates"][-1]["review"], "address-conflict")
        rows[-1]["IPAddress"] = "192.0.2.223"
        result = intake.assess(rows, DEV)
        self.assertEqual(result["not_in_export"], ["13"])
        self.assertEqual(
            [r["review"] for r in result["candidates"][:4]],
            ["address-conflict", "address-conflict", "changed-address", "address-conflict"],
        )
        self.assertEqual(result["candidates"][-1]["review"], "new")
        self.assertNotIn("password", str(result))
