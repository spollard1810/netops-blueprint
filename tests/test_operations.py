import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from lab.operations import EX, NOW, rehearse, setup
from netops import change, maintenance, profiles, qualification, transition
from netops_inventory.model import load
from tools import identity
from tools.migration.bindings import compile_links
from tools.migration.cutover import CHECKS, STATE
from tools.migration.cutover import assess as cutover
from tools.migration.ownership import assess


class IdentityTests(unittest.TestCase):
    def test_custody_refuses_single_share_pending_rekey_and_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            custody = state / "external-custody"
            recovery = state / "vault.json"
            recovery.write_text(json.dumps({"root_token": "lab", "keys": ["lab"]}))
            for flag in ("installed", "vault-ready"):
                (state / flag).touch()
            status = {"sealed": False, "t": 1, "n": 1, "type": "shamir", "cluster_id": "alpha"}
            with (
                patch.object(identity, "STATE", state),
                patch.object(identity, "RECOVERY", state),
                patch.object(identity, "CUSTODY", custody),
                patch.object(identity, "vault") as vault,
            ):
                vault.return_value = status
                with self.assertRaisesRegex(ValueError, "quorum"):
                    identity.retire_bootstrap()
                quorum = status | {"t": 2, "n": 3}
                vault.side_effect = [quorum, {"started": True}]
                with self.assertRaisesRegex(ValueError, "verification"):
                    identity.retire_bootstrap()
                self.assertTrue(recovery.exists())
                self.assertFalse(custody.exists())
                vault.side_effect = [quorum, {"started": False}, None]
                identity.retire_bootstrap()
                self.assertFalse(recovery.exists())
                self.assertEqual(json.loads(custody.read_text())["threshold"], 2)
                for invalid in (status, quorum | {"cluster_id": "other"}, quorum | {"sealed": True}):
                    vault.side_effect = [{"initialized": True}, invalid]
                    with self.assertRaises(ValueError):
                        identity.unseal()
                vault.side_effect = [{"initialized": False}]
                with self.assertRaisesRegex(ValueError, "missing Vault data"):
                    identity.unseal()

    def test_source_fence_and_rollback_divergence(self):
        source = {
            app: dict.fromkeys((*fields, "local_accounts"), "b" * 64) | {"version": "1.0"}
            for app, fields in STATE.items()
        }
        data = dict(
            source=source,
            candidate={k: v.copy() for k, v in source.items()},
            backup_manifest_sha256="a" * 64,
            ticket="CHG-1300",
            mode="cutover",
            checks=dict.fromkeys(CHECKS, True),
            old_writers_stopped=False,
            new_writers_stopped=True,
            new_writes=False,
        )
        self.assertEqual(cutover(data)["holds"], ["fence old writers"])
        data["old_writers_stopped"] = True
        self.assertFalse(cutover(data)["blocked"])
        data["candidate"]["awx"]["key_references"] = "c" * 64
        self.assertIn("awx: key_references", cutover(data)["holds"])
        data.update(mode="rollback", new_writes=True)
        self.assertIn("reconcile post-cutover writes before rollback", cutover(data)["holds"])

    def test_no_shared_sources_or_elevated_reads(self):
        policy = load(EX / "awx/bindings.yml")
        mapping = load(EX / "awx/operations.yml")
        result = compile_links(policy, mapping)
        self.assertEqual(
            {r["metadata"]["secret_path"] for r in result},
            {"poc/switch-read", "poc/switch-write", "poc/solarwinds-read"},
        )
        with self.assertRaises(ValueError):
            compile_links(policy, mapping | {"description": [14]})
        policy["credentials"]["switch-write"]["source"] = 202
        with self.assertRaises(ValueError):
            compile_links(policy, mapping)

    def test_multiple_triggers_and_missing_approval(self):
        files = [
            load(Path("automation/catalog.yml")),
            load(EX / "awx/templates.json"),
            load(EX / "awx/operations.yml"),
        ]
        routes = load(EX / "awx/routes.yml")
        self.assertFalse(assess(*files, routes)["blocked"])
        routes["routes"].append(
            dict(routes["routes"][0], route="parallel", approval_before_write=False)
        )
        with self.assertRaises(ValueError):
            assess(*files, routes)
        routes["count"] += 1
        issues = assess(*files, routes)["issues"]
        self.assertEqual(len(issues), 2)
        self.assertEqual(issues[-1]["writers"], ["facts-ingest", "parallel"])


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.devices, self.facts, self.monitoring = setup()
        self.policy = load(EX / "service-paths.yml")
        self.data = load(EX / "site-snapshot.yml")

    def test_loopback_lifecycle_and_redundancy(self):
        result = rehearse()
        self.assertEqual(
            result["alerts"],
            {"notify": ["edge-01", "leaf-01"], "suppressed": ["access-01", "access-02"]},
        )
        self.assertEqual(result["replacement"]["node_id"], "5")
        self.assertEqual(result["history"][1]["prior"]["serial"], "LAB1004")
        self.assertEqual(result["replacement"]["serial"], "LAB2004")
        self.assertFalse(result["retired"]["active"])
        self.assertEqual(result["retired"]["node_id"], "4")
        self.assertEqual(len(result["profiles"]), 5)
        report = result["impact"]
        self.assertEqual(report["lost_path"], ["access-01", "access-02", "leaf-01"])
        self.assertEqual([r["switch"] for r in report["at_risk"]], ["leaf-01", "access-02"])
        self.assertEqual(report["verify_redundancy"][0]["name"], "printer-01")
        self.assertEqual(report["unresolved_site_endpoints"][0]["name"], "nvr-02.East lobby")
        self.assertEqual(report["health"], {"up": 10, "down": 1, "unknown": 1, "stale": 1})
        self.assertEqual(report["capacity"]["ports_total"], 192)
        self.assertIn("access-01", report["attention"])
        self.assertNotIn("poe_watts_total", report["capacity"])

    def test_partial_ambiguous_and_cyclic(self):
        def report(now=NOW):
            return maintenance.report(self.devices, self.policy, self.data, "leaf-01", now)

        self.data["nodes"].append(dict(self.data["nodes"][0], switch="192.0.2.9"))
        self.assertEqual(len(report()["unresolved_site_endpoints"]), 2)
        with self.assertRaises(ValueError):
            report(NOW + timedelta(hours=1))
        self.policy["paths"].append(["access-02", "leaf-01"])
        with self.assertRaisesRegex(ValueError, "cyclic"):
            report()
        self.data["complete"] = False
        with self.assertRaisesRegex(ValueError, "complete"):
            report()

    def test_changed_state_and_dependency_blocks(self):
        analysis = maintenance.report(self.devices, self.policy, self.data, "leaf-01", NOW)
        state = self.monitoring.snapshot()
        request = dict(
            action="retire",
            ticket="CHG-70",
            serial="LAB1004",
            asset="leaf-01",
            backup_revision="1" * 40,
            reviewed_impact=change.digest(analysis),
        )
        with self.assertRaisesRegex(ValueError, "dependents"):
            transition.plan(state, request, analysis, self.devices, Path("catalog"))
        with self.assertRaisesRegex(ValueError, "serial already"):
            transition.plan(
                state,
                dict(request, action="replace", replacement="LAB1000", version="test"),
                analysis,
                self.devices,
                Path("catalog"),
            )
        plan = transition.plan(
            state, dict(action="dependencies", ticket="CHG-71"), analysis, self.devices, Path("catalog")
        )
        state["assets"]["leaf-01"]["active"] = False
        with self.assertRaisesRegex(ValueError, "state changed"):
            self.monitoring.dispatch("Commit", {"plan": plan, "approval": change.digest(plan)})

    def test_hardware_and_profile_gates(self):
        policy = load(EX / "firmware.yml")
        rows = qualification.matrix(self.devices, self.facts, policy, Path("catalog"))
        self.assertTrue(all("archive" in row["pending"] for row in rows))
        d = self.devices[0]
        fact = self.facts[d.name]
        request = dict(
            asset=d.name,
            serial=fact["serial"],
            version=fact["version"],
            location={"before": "staging", "after": "rack5"},
        )
        self.assertEqual(
            profiles.preview(d, fact, request)["plan"]["inverse"], ["snmp-server location staging"]
        )
        request["location"]["after"] = "lab\nreload"
        with self.assertRaises(ValueError):
            profiles.preview(d, fact, request)
        fact["version"] = "unsupported"
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            qualification.matrix(self.devices, self.facts, policy, Path("catalog"))
