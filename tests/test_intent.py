import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pyrage
import yaml
from jsonschema import ValidationError

from netops import assessment, change, intent, intent_change, intent_jobs, intent_parse
from netops.cli import parser, run
from netops_inventory.model import inventory, load
from tools import environment

EX = Path("examples/intent")
INV = Path("examples/inventory.yml")
DEV = inventory(INV)
NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
OBS = "c" * 40
BASE = "a" * 40
PORT = "GigabitEthernet1/0/1"


def record(name, at=NOW):
    raw = (EX / name).read_bytes()
    return {
        "serial": "LAB1000",
        "firmware": "17.12.4",
        "captured": at.isoformat(),
        "digest": sha256(raw).hexdigest(),
    }, raw


class Intent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.policy = EX / "policy.yml"
        self.spec = intent.resolve(DEV[0], self.policy)
        self.data = {BASE: record("approved.cfg", NOW - timedelta(days=1)), OBS: record("observed.cfg")}

    def test_classification(self):
        for a, b, c, state in [
            ("a", "a", "a", "compliant"),
            ("b", "a", "a", "pending"),
            ("a", "a", "b", "drift"),
            ("b", "a", "b", "verify"),
            ("b", "a", "c", "conflict"),
        ]:
            self.assertEqual(assessment.classify("hostname", "audit_only", a, b, c, True), state)
        self.assertEqual(
            assessment.classify("hostname", "audit_only", "a", None, "a", False), "baseline_review"
        )
        self.assertEqual(
            assessment.classify("ntp", "required", ["a"], ["a"], ["b", "a"], True), "compliant"
        )
        self.assertEqual(
            assessment.classify("ntp", "authoritative", ["a"], ["a"], ["b", "a"], True), "drift"
        )

    def test_exit_gate_requires_evidence_across_entire_scope(self):
        for status in assessment.ORDER:
            expected = 0 if status in {"compliant", "exception"} else 2
            for op in ("audit", "report", "fleet"):
                single = {"status": status}
                if op == "fleet":
                    result = {"devices": [{"status": "compliant"}, single]}
                    params = [str(self.policy), "revisions.json"]
                else:
                    result = single
                    params = ["access-01", str(self.policy), OBS]
                args = parser().parse_args(["--inventory", str(INV), "intent-" + op, *params])
                with (
                    patch.object(intent_jobs, "run", return_value=result),
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(run(args), expected, (op, status))

    def test_normalization_does_not_mislabel_partial_evidence(self):
        raw = self.data[OBS][1]
        preferred = raw.replace(b"ntp server 192.0.2.50", b"ntp server 192.0.2.50 prefer")
        self.assertEqual(intent_parse.project(self.spec, preferred)["ntp"], ["192.0.2.50"])
        for sample in (
            raw.replace(b"ntp server ", b"ntp server vrf green "),
            raw.split(b"interface ")[0],
            raw + b"\n   % Incomplete command\n",
        ):
            meta = self.data[OBS][0] | {"digest": sha256(sample).hexdigest()}
            with patch.object(assessment, "evidence", return_value=self.data | {OBS: (meta, sample)}):
                self.assertEqual(
                    assessment.evaluate(DEV[0], self.spec, OBS, now=NOW)["status"], "unknown"
                )
        self.assertEqual(
            assessment.classify("dns", "required", ["b", "a"], ["a", "b"], ["a"], True), "drift"
        )

    def test_render_hierarchy_and_parse_all_examples(self):
        self.assertNotIn("192.0.2.10", self.spec["rendered"])
        self.assertIn("198.51.100.11", self.spec["rendered"])
        self.assertNotIn("1/0/24", self.spec["rendered"])
        for device in DEV[:5]:
            spec = intent.resolve(device, self.policy)
            self.assertEqual(
                intent_parse.project(spec, spec["rendered"].encode()),
                intent_parse.resources(spec["values"]),
                device.platform,
            )
        for device, raw in [
            (
                DEV[5],
                b"<config><devices><entry><deviceconfig><system><hostname>fw-01</hostname></system></deviceconfig></entry></devices></config>",
            ),
            (DEV[6], b'{"element":{"name":"wan-01","id":"100006"}}'),
        ]:
            spec = intent.resolve(device, self.policy)
            self.assertIn("ntp", spec["unsupported"])
            self.assertEqual(intent_parse.project(spec, raw), {"hostname": device.name})

    def test_scope_and_invalid_input(self):
        dest = self.root / "intent"
        shutil.copytree(EX, dest)
        layer = dest / "access-01.yml"
        for invalid in [
            'ntp: ["not-ip"]',
            'logging: ["192.0.2.1\\ncommand"]',
            "interfaces: {GigabitEthernet1/0/24: {profile: camera}}",
            "interfaces: {GigabitEthernet1/0/23: {profile: workstation}}",
            "interfaces: {GigabitEthernet1/0/2: {profile: camera, access_vlan: 4095}}",
            "ntp: [192.0.2.1]\nntp: [192.0.2.2]",
        ]:
            layer.write_text(invalid)
            with self.assertRaises((ValueError, ValidationError)):
                intent.resolve(DEV[0], dest / "policy.yml")
        with self.assertRaises(ValueError):
            intent_parse.project(
                self.spec, b"hostname access-01\ninterface GigabitEthernet1/0/1\n switchport mode trunk"
            )

    def test_cache_rechecks_dates_identity_and_exceptions(self):
        cache = self.root / "cache"
        self.spec["pin"]["exceptions"][0]["expires"] = (NOW + timedelta(minutes=1)).isoformat()
        first = assessment.compare(self.spec, OBS, self.data, NOW, cache)
        findings = first["resources"]
        self.assertEqual(findings["ntp"]["state"], "exception")
        self.assertEqual(findings["description:" + PORT]["state"], "drift")
        self.assertEqual(findings["access_vlan:" + PORT]["state"], "drift")
        self.assertEqual(findings["logging"]["state"], "compliant")
        self.assertEqual(findings["routing"]["state"], "protected")
        self.assertNotIn("Legacy camera", cache.read_text())
        with patch("netops.assessment.project", side_effect=AssertionError):
            self.assertEqual(assessment.compare(self.spec, OBS, self.data, NOW, cache), first)
        self.assertEqual(
            assessment.compare(self.spec, OBS, self.data, NOW + timedelta(minutes=1), cache)[
                "resources"
            ]["ntp"]["state"],
            "expired",
        )
        self.assertEqual(
            assessment.compare(self.spec, OBS, self.data, NOW + timedelta(hours=2), cache)["status"],
            "stale",
        )
        self.data[OBS][0]["serial"] = "OTHER"
        self.assertEqual(assessment.compare(self.spec, OBS, self.data, NOW, cache)["status"], "unknown")

    def test_reviews_do_not_hide_other_drift(self):
        pin = self.spec["pin"]
        pin["exceptions"][0]["permitted"] = ["192.0.2.99"]
        pin["decisions"] = [
            {k: v for k, v in pin["exceptions"][0].items() if k != "permitted"}
            | {"resource": "description:" + PORT, "action": "defer"}
        ]
        findings = assessment.compare(self.spec, OBS, self.data, NOW)["resources"]
        self.assertNotEqual(findings["ntp"]["state"], "exception")
        self.assertEqual(findings["description:" + PORT]["decision"], "defer")
        self.assertEqual(findings["access_vlan:" + PORT]["state"], "drift")
        pin["exceptions"][0]["serial"] = "OTHER"
        with self.assertRaises(ValueError):
            assessment.compare(self.spec, OBS, self.data, NOW)

    def test_adoption_is_encrypted_and_scoped(self):
        proposal = assessment.candidate(self.spec, self.data[OBS][1])
        self.assertNotIn("GigabitEthernet1/0/24", proposal["interfaces"])
        key = pyrage.x25519.Identity.generate()
        path = self.root / "candidate.age"
        with patch.dict(os.environ, AGE_RECIPIENTS=str(key.to_public())):
            intent_jobs.encrypted_candidate(path, proposal)
            with self.assertRaises(FileExistsError):
                intent_jobs.encrypted_candidate(path, proposal)
        self.assertNotIn(b"Legacy camera", path.read_bytes())
        self.assertEqual(yaml.safe_load(pyrage.decrypt(path.read_bytes(), [key])), proposal)

    def test_no_credential_or_deployment_in_audit(self):
        args = parser().parse_args(
            ["--inventory", str(INV), "intent-audit", "access-01", str(self.policy), OBS]
        )
        with patch.dict(os.environ, DEVICE_PASSWORD="not-a-password"), self.assertRaises(ValueError):
            run(args)
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("netops.collectors.collect", side_effect=AssertionError),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(run(args), 2)
            self.assertEqual(json.loads(out.getvalue())["status"], "unknown")

    def test_fleet_missing_revision_and_unsupported(self):
        path = self.root / "revisions.json"
        path.write_text("{}")
        args = parser().parse_args(
            ["--inventory", str(INV), "intent-fleet", str(self.policy), str(path)]
        )
        rows = intent_jobs.fleet(DEV, args)
        self.assertEqual(rows["sites"], {"lab": {"unknown": 7}})
        self.assertTrue(all(r["captured"] is None for r in rows["devices"]))

    def test_baseline_replacement_never_approves_a_new_chassis(self):
        self.data[BASE][0]["serial"] = "older-chassis"
        self.assertEqual(assessment.compare(self.spec, OBS, self.data, NOW)["status"], "unknown")
        self.assertIsNone(assessment.compare(self.spec, OBS, self.data, NOW)["valid_until"])

    def test_controlled_candidate_needs_separate_writer(self):
        report = assessment.compare(self.spec, OBS, self.data, NOW)
        impact = {"site": "lab", "target": "access-01", "attention": []}
        req = {
            "ticket": "CHG-2",
            "asset": "access-01",
            "interface": PORT,
            "opens": NOW.isoformat(),
            "closes": (NOW + timedelta(minutes=20)).isoformat(),
            "observed": OBS,
            "intent": self.spec["revision"],
            "impact": change.digest(impact),
            "reviewer": "engineer-a",
            "requester": "engineer-b",
        }

        def proposal():
            return intent_change.propose(
                DEV[0], self.spec, req, report, self.data[OBS][1], impact, {}, NOW
            )

        with self.assertRaises(ValueError):
            proposal()
        self.spec["pin"]["stage"] = "change_eligible"
        self.assertEqual(proposal()["change"]["after"], "West entrance camera")
        req["interface"] = "GigabitEthernet1/0/24"
        with self.assertRaises(ValueError):
            proposal()
        req.update(interface=PORT, closes=NOW.isoformat())
        with self.assertRaises(ValueError):
            proposal()


class Settings(unittest.TestCase):
    def setUp(self):
        self.cfg = load(environment.SAMPLE)

    def test_reject_credentials_and_cross_role_settings(self):
        for field, value in [
            ("archive", "ssh://git:pw@invalid/repo.git"),
            ("project", "https://personal.invalid/blueprint"),
            ("project", self.cfg["git"]["archive"]),
            ("known_hosts", "/tmp/../key"),
        ]:
            with self.assertRaises(ValueError):
                environment.validate(self.cfg | {"git": self.cfg["git"] | {field: value}})
        self.cfg["profiles"]["audit"]["fields"]["DEVICE_PASSWORD"] = "password"
        with self.assertRaises(ValueError):
            environment.validate(self.cfg)

    def test_disabled_missing_and_ephemeral_file(self):
        with patch("tools.environment.lookup") as lookup:
            with self.assertRaises(ValueError), environment.inject(self.cfg, "project"):
                self.fail()
            lookup.assert_not_called()
            self.cfg["profiles"]["project"]["enabled"] = True
            lookup.return_value = {}
            with self.assertRaises(ValueError), environment.inject(self.cfg, "project"):
                self.fail()
            for value in ["synthetic-1", "synthetic-2"]:
                lookup.return_value = {"private_key": value}
                with environment.inject(self.cfg, "project") as env:
                    path = Path(env["GIT_KEY_FILE"])
                    self.assertEqual(path.read_text().strip(), value)
                    self.assertNotIn(value, str(env))
                    self.assertNotIn("DEVICE_PASSWORD", env)
                self.assertFalse(path.exists())
            self.assertNotIn("synthetic", json.dumps(environment.bindings(self.cfg)))

    def test_verify_awx_secret_separation(self):
        self.cfg["profiles"]["audit"]["enabled"] = True
        self.cfg["profiles"]["report"]["enabled"] = True
        plans = environment.bindings(environment.validate(self.cfg))
        self.assertEqual(set(plans["audit"]["inputs"]), {"git_key_file", "age_identity_file"})
        self.assertIn("netbox_token", plans["report"]["inputs"])
        self.assertNotIn("device_password", str(plans))
        self.assertNotIn("INTENT_CANARY", str(plans))
