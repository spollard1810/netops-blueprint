import io
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pyrage
import yaml
from jsonschema import ValidationError

from netops import backup, change, cli, collectors, config_diff, diode, netbox
from netops.catalog import components, definition
from netops.snippets import render
from netops_inventory import source
from netops_inventory.model import Facts, inventory, load

EX = Path("examples")
DEV = inventory(EX / "inventory.yml")
RAW = load(EX / "facts.json")
SWITCH = {
    "ios": (
        "Cisco IOS XE Software, Version 17.12.4\nModel Number : C9300-24T\nSystem Serial Number : LAB1000",
        "",
    ),
    "nxos": (
        "  NXOS: version 10.3(4a)",
        'NAME: "Chassis", DESCR: "Nexus"\nPID: N9K-C93180YC-EX , VID: V01, SN: LAB1001',
    ),
    "aoscx": (
        "Product Name : JL678A 6100\nChassis Serial Nbr : LAB1002\nArubaOS-CX Version : FL.10.13.1000",
        "",
    ),
    "aos": (
        "Software revision : WC.16.11.0015  Serial Number : LAB1003",
        "Chassis: Aruba JL253A Switch",
    ),
    "eos": ("Arista DCS-7050SX3-48YC8-F\nSerial number: LAB1004\nSoftware image version: 4.32.2F", ""),
}


def records():
    for d in DEV:
        facts = Facts(**RAW[d.name])
        yield d, facts, definition(Path("catalog"), d, facts)


class InventoryTests(unittest.TestCase):
    def test_all_poc_hardware_and_renderers(self):
        self.assertEqual(len(DEV), 13)
        self.assertEqual({d.platform for d in DEV}, set(SWITCH) | {"panos", "ion"})
        for device, _facts, row in records():
            with self.subTest(device=device.name):
                self.assertIn("dcim/interface-templates", {p for p, _ in components(row)})
                result = render(Path("snippets"), device, EX / "identity.yml")
                self.assertIn("lab-edge-01", result)
                if device.platform == "ion":
                    self.assertEqual(json.loads(result), [{"name": "lab-edge-01"}])
                self.assertEqual(row["model"], device.model)
        self.assertEqual(
            render(Path("snippets"), DEV[4], EX / "description.yml"),
            "interface Ethernet1\n description Camera uplink",
        )

    def test_invalid_description_and_unknown_model(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "bad.yml"
            path.write_text(
                '- snippet: description\n  inputs: {interface: Ethernet1, description: "text;next"}'
            )
            with self.assertRaises(ValidationError):
                render(Path("snippets"), DEV[4], path)
        with self.assertRaises(ValueError):
            definition(Path("catalog"), DEV[0], Facts("other", "ABC", "1"))

    def test_swis_identity_and_collision(self):
        rows = load(EX / "swis.json")
        rows[0]["IPAddress"] = "192.0.2.250"
        self.assertEqual(source.proposal(DEV, rows[::-1])[0]["address"], "192.0.2.250")
        for bad in (rows[1:], rows + [rows[0]], rows + [{"NodeID": 123}]):
            with self.assertRaises(ValueError):
                source.proposal(DEV, bad)
        rows[1]["IPAddress"] = rows[0]["IPAddress"]
        with self.assertRaises(ValueError):
            source.proposal(DEV, rows)

    def test_switch_parsing(self):
        for d in DEV[:5]:
            self.assertEqual(
                collectors.switch_facts(d.platform, *SWITCH[d.platform]), Facts(**RAW[d.name])
            )
        with self.assertRaises(ValueError):
            collectors.switch_facts("ios", SWITCH["ios"][0] + "\nSystem Serial Number : B")
        # vEOS 4.23 (lab switch): the model line has no "Arista" prefix.
        veos = " vEOS\nHardware version:    \nSerial number:       LABSW1000001\n\nSoftware image version: 4.23.2.1F\n"
        self.assertEqual(
            collectors.switch_facts("eos", veos), Facts("vEOS", "LABSW1000001", "4.23.2.1F")
        )

    @patch.dict(
        os.environ, PANOS_API_KEY="test", ION_URL="https://controller.invalid", ION_TOKEN="test"
    )
    @patch("netops_inventory.ion.request")
    @patch("netops_inventory.panos.request")
    def test_controller_snapshots(self, request, ion_request):
        from types import SimpleNamespace

        request.side_effect = [
            SimpleNamespace(content=s)
            for s in [
                b'<response status="success"><result><system><model>PA-440</model><serial>LAB1005</serial><sw-version>11.1.4</sw-version></system></result></response>',
                b'<response status="success"><result><config><devices/></config></result></response>',
            ]
        ]
        facts, config = collectors.collect(DEV[5], backup=True)
        self.assertEqual(facts, Facts(**RAW["fw-01"]))
        self.assertIn(b"<devices", config)
        ion_request.side_effect = [
            SimpleNamespace(
                json=lambda: {
                    "id": "100006",
                    "model": "ION 3200",
                    "serial_number": "LAB1006",
                    "site_id": "20",
                    "software_version": "6.4.1",
                }
            ),
            SimpleNamespace(json=lambda: {"items": [{"name": "port1"}]}),
        ]
        facts, config = collectors.collect(DEV[6], backup=True)
        self.assertEqual(facts.interfaces, ("port1",))
        self.assertEqual(json.loads(config)["element"]["serial_number"], "LAB1006")
        entities = diode.entities([(DEV[6], facts, list(records())[6][2])])
        self.assertEqual(len(entities), 2)
        self.assertEqual(entities[0].device.name, "wan-01")

    @patch.dict(os.environ, NETBOX_URL="https://netbox.invalid", NETBOX_TOKEN="test")
    def test_additive_plan(self):
        with patch.object(
            netbox.NetBox, "api", return_value={"count": 0, "results": [], "next": None}
        ) as reads:
            with self.assertRaisesRegex(ValueError, "state changed after approval"):
                netbox.sync(list(records()), apply=True, expected=[])
            self.assertTrue(all(call.args[0] == "GET" for call in reads.call_args_list))
        with patch.object(
            netbox.NetBox, "api", return_value={"count": 0, "results": [], "next": None}
        ) as calls:
            changes = netbox.sync(list(records()))
            self.assertTrue(all(c.args[0] == "GET" for c in calls.call_args_list))
            self.assertEqual(sum(c["path"] == "dcim/device-types" for c in changes), 7)
            self.assertEqual(sum(c["path"] == "dcim/interface-templates" for c in changes), 7)
            self.assertEqual(sum(c["path"] == "dcim/devices" for c in changes), len(DEV))
        with (
            patch.object(
                netbox.NetBox,
                "one",
                return_value={"assigned_object_type": "dcim.interface", "assigned_object_id": 6},
            ),
            self.assertRaises(ValueError),
        ):
            netbox.NetBox().management({"id": 1}, "192.0.2.1", 5)


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.device = DEV[4]
        self.plan = change.plan(self.device, EX / "change.yml")
        self.approval = change.digest(self.plan)

    def raw(self, value, port="Ethernet1", info=SWITCH["eos"][0]):
        config = f"hostname leaf-01\ninterface {port}\n"
        config += f" description {value}\n" if value is not None else ""
        return {"info": info, "config": config + "!\ninterface Ethernet2\n description neighbour\n"}

    def test_reject_stale_approval(self):
        self.plan["change"]["after"] = "new value"
        with self.assertRaises(ValueError):
            change.description(self.device, self.plan, self.raw("Lab uplink"), self.approval)
        with self.assertRaises(ValueError):
            change.description(self.device, self.plan, None, "0" * 64)

    def test_first_pass_names_only_the_reviewed_endpoint(self):
        found = change.description(self.device, self.plan, None)
        self.assertEqual(
            found["target"],
            {
                "name": "leaf-01",
                "address": self.device.address,
                "platform": "eos",
                "network_os": "arista.eos.eos",
                "observe": {"info": "show version", "hardware": None, "config": "show running-config"},
            },
        )
        with self.assertRaisesRegex(ValueError, "eligible"):
            change.target(replace(self.device, role="firewall"))

    def test_protected_and_unsupported_ports_are_refused(self):
        ios = DEV[0]
        for device, port in [(ios, ios.transit_ports[0]), (ios, "Gi1/0/2"), (DEV[3], "1")]:
            with tempfile.TemporaryDirectory() as tmp, self.subTest(port=port):
                path = Path(tmp) / "change.yml"
                path.write_text(
                    yaml.safe_dump(dict(load(EX / "change.yml"), device=device.name, interface=port))
                )
                with self.assertRaisesRegex(ValueError, "unsupported platform or interface"):
                    change.plan(device, path)

    def test_vars_per_platform(self):
        cases = {
            "ios": (DEV[0], "GigabitEthernet1/0/2", "interface {}\n description {}\n"),
            "nxos": (DEV[1], "Ethernet1/1", "interface {}\n  description {}\n"),
            "aoscx": (DEV[2], "1/1/1", "interface {}\n    description {}\n"),
            "eos": (DEV[4], "Ethernet1", "interface {}\n description {}\n"),
        }
        for platform, (device, port, block) in cases.items():
            with tempfile.TemporaryDirectory() as tmp, self.subTest(platform=platform):
                path = Path(tmp) / "change.yml"
                path.write_text(
                    yaml.safe_dump(
                        dict(
                            load(EX / "change.yml"),
                            device=device.name,
                            interface=port,
                            serial=RAW[device.name]["serial"],
                        )
                    )
                )
                document = change.plan(device, path)
                info, hardware = SWITCH[platform]
                raw = {
                    "info": info,
                    "hardware": hardware,
                    "config": "hostname x\n" + block.format(port, "Lab uplink"),
                }
                found = change.description(device, document, raw)
                self.assertEqual(
                    found["write"],
                    {
                        "asset": device.name,
                        "ticket": "CHG-1042",
                        "platform": platform,
                        "interface": port,
                        "before": "Lab uplink",
                        "description": "Camera uplink",
                        "parents": [f"interface {port}"],
                        "lines": ["description Camera uplink"],
                    },
                )
                self.assertEqual(change.target(device)["network_os"], change.NETWORK_OS[platform])

    @patch("netops.backup.save", return_value="a" * 40)
    def test_preconditions_archive_and_readback(self, save):
        def gate(raw, approval=None, **kwargs):
            return change.description(self.device, self.plan, raw, approval, **kwargs)

        plain = gate(self.raw("Lab uplink"))
        self.assertEqual(plain["sha256"], self.approval)
        self.assertFalse(plain["converged"])
        self.assertIsNone(plain["backup"])
        save.assert_not_called()
        for raw in [
            self.raw("wrong"),
            self.raw("Lab uplink", port="Ethernet10"),
            self.raw("Lab uplink", info=SWITCH["eos"][0].replace("LAB1004", "LAB9999")),
            {
                "info": SWITCH["eos"][0],
                "config": "hostname leaf-01\ninterface Ethernet1\n description a\n description b\n",
            },
            {"info": SWITCH["eos"][0], "config": "no hostname here"},
        ]:
            with self.assertRaises(ValueError):
                gate(raw, self.approval)
        save.assert_not_called()

        done = gate(self.raw("Camera uplink"), self.approval)
        self.assertTrue(done["converged"])
        save.assert_not_called()

        raw = self.raw("Lab uplink")
        applied = gate(raw, self.approval)
        self.assertEqual(applied["backup"], "a" * 40)
        self.assertEqual(save.call_args.args[1], raw["config"].encode())
        self.assertEqual(applied["config_sha256"], sha256(raw["config"].encode()).hexdigest())

        save.reset_mock()
        with self.assertRaisesRegex(ValueError, "moved"):
            gate(
                raw,
                self.approval,
                recheck=lambda facts, config: (_ for _ in ()).throw(ValueError("moved")),
            )
        save.assert_not_called()
        save.side_effect = RuntimeError("archive offline")
        with self.assertRaises(RuntimeError):
            gate(raw, self.approval)

        self.assertEqual(
            gate(self.raw("Camera uplink"), self.approval, verify=True)["status"],
            "verified running config",
        )
        with self.assertRaisesRegex(RuntimeError, "verification"):
            gate(self.raw("Lab uplink"), self.approval, verify=True)
        with self.assertRaises(ValueError):
            gate(self.raw("Camera uplink"), "0" * 64, verify=True)

    def test_description_removal_sends_no_description(self):
        document = {"target": self.plan["target"], "change": dict(self.plan["change"], after="")}
        found = change.description(self.device, document, self.raw("Lab uplink"))
        self.assertEqual(found["write"]["lines"], ["no description"])

    def test_cli_refuses_unreviewed_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            observed = Path(tmp) / "observed.json"
            observed.write_text(json.dumps({"leaf-01": self.raw("Lab uplink")}))
            base = [
                "--inventory",
                str(EX / "inventory.yml"),
                "change",
                "leaf-01",
                str(EX / "change.yml"),
            ]

            def run(*extra):
                out = io.StringIO()
                with patch("sys.stdout", out):
                    cli.run(cli.parser().parse_args(base + list(extra)))
                return json.loads(out.getvalue())

            self.assertEqual(run()["sha256"], self.approval)
            self.assertEqual(run("--emit-vars")["target"]["name"], "leaf-01")
            with patch("netops.backup.save", return_value="b" * 40) as save:
                with self.assertRaises(ValueError):
                    run("--emit-vars", "--observed", str(observed), "--approve", "0" * 64)
                save.assert_not_called()
                ok = run("--emit-vars", "--observed", str(observed), "--approve", self.approval)
                self.assertEqual(ok["backup"], "b" * 40)
                self.assertEqual(ok["write"]["lines"], ["description Camera uplink"])
            with self.assertRaisesRegex(ValueError, "automation/write"):
                run("--approve", self.approval)

    def test_encrypted_git_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "archive.git"

            def git(*args):
                return subprocess.run(["git", *args], capture_output=True, check=True).stdout

            git("init", "--bare", "-b", "main", str(repo))
            seed = Path(tmp) / "seed"
            git("init", "-b", "main", str(seed))
            git(
                "-C",
                str(seed),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=t@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "seed",
            )
            git("-C", str(seed), "push", str(repo), "main")
            key = pyrage.x25519.Identity.generate()
            remote = "ssh://git@backup.invalid/net/configs.git"
            with patch.dict(
                os.environ,
                AGE_RECIPIENTS=str(key.to_public()),
                BACKUP_REMOTE=remote,
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="url." + repo.as_posix() + ".insteadOf",
                GIT_CONFIG_VALUE_0=remote,
            ):
                rev = backup.save(self.device, b"private configuration")
                identity = Path(tmp) / "identity"
                identity.write_text(str(key))
                os.environ["AGE_IDENTITY_FILE"] = str(identity)
                same = backup.save(self.device, b"private configuration")
                after = backup.save(self.device, b"changed configuration")
                self.assertFalse(config_diff.compare(self.device, rev, same)["changed"])
                policy = {"device": self.device.name, "baseline": rev, "approved": {}}
                self.assertEqual(
                    config_diff.compliance(self.device, policy, same)["status"], "baseline"
                )
                self.assertEqual(config_diff.compliance(self.device, policy, after)["status"], "drift")
                policy["approved"][after] = "CHG-1077"
                observed = backup.save(self.device, b"changed configuration")
                report = config_diff.compliance(self.device, policy, observed)
                self.assertEqual(report["matching_tickets"], ["CHG-1077"])
                self.assertNotIn("configuration", json.dumps(report))
                wrong = policy | {"device": "leaf-02"}
                with self.assertRaises(ValueError):
                    config_diff.compliance(self.device, wrong, observed)
                artifact = Path(tmp) / "patch.age"
                report = config_diff.compare(self.device, rev, after, artifact)
                self.assertEqual((report["added"], report["removed"], report["hunks"]), (1, 1, 1))
                self.assertNotIn("configuration", json.dumps(report))
                self.assertIn(b"-private configuration", pyrage.decrypt(artifact.read_bytes(), [key]))
                with self.assertRaisesRegex(ValueError, "commit IDs"):
                    config_diff.compare(self.device, "HEAD", after)
                identity.write_text(str(pyrage.x25519.Identity.generate()))
                with self.assertRaises(pyrage.DecryptError):
                    config_diff.compare(self.device, rev, after)
                os.environ["AGE_IDENTITY_FILE"] = str(identity)
                identity.write_text(str(key))
                evidence = Facts(self.device.model, "LAB1004", "4.32.2F")
                config = b"hostname leaf-01\nntp server 192.0.2.50\n"
                receipt = backup.save(self.device, config, facts=evidence)
                meta, body = config_diff._snapshots(self.device, receipt, evidence=True)[receipt]
                self.assertEqual(body, config)
                self.assertEqual(meta["serial"], "LAB1004")
                from netops import assessment, intent

                report = assessment.evaluate(
                    self.device, intent.resolve(self.device, EX / "intent/policy.yml"), receipt
                )
                self.assertEqual(report["status"], "baseline_review")
                self.assertNotIn("192.0.2.50", json.dumps(report))
                self.assertEqual(
                    assessment.evaluate(
                        self.device, intent.resolve(self.device, EX / "intent/policy.yml"), rev
                    )["status"],
                    "unknown",
                )
            blob = git("-C", str(repo), "show", rev + ":leaf-01.age")
            self.assertNotIn(b"private configuration", blob)
            self.assertEqual(pyrage.decrypt(blob, [key]), b"private configuration")
