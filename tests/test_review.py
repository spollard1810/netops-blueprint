"""Observed state (netops.observed), pull-request change review (tools.review) and branch protection (tools.gitea)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from netops import intent, observed
from netops_inventory.model import Facts, inventory
from tools import gitea, review

ROOT = Path(__file__).resolve().parents[1]
INTENT = ROOT / "intent"
LAB = {d.name: d for d in inventory(ROOT / "inventory/devices.yml")}
EXAMPLES = {d.name: d for d in inventory(ROOT / "examples/inventory.yml")}
FACTS = Facts("vEOS", "LABSW1000001", "4.23.2.1F")
SECRETS = ("secret 0", "snmp-server community", "ip route", "Management1", "Loopback0")


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class ObservedState(unittest.TestCase):
    def test_lab_switch_publishes_only_managed_endpoint_lines(self):
        text = (ROOT / "lab/devices/configs/lab-sw1.cfg").read_text(encoding="utf-8")
        cfg = observed.render(LAB["lab-sw1"], observed.managed(LAB["lab-sw1"], text), INTENT)
        self.assertEqual(
            cfg,
            "hostname lab-sw1\nvlan 10\ninterface Ethernet2\n switchport access vlan 10\n",
        )
        for word in SECRETS + ("lab-sw2 Ethernet1", "@"):
            self.assertNotIn(word, cfg)

    def test_a_switch_in_its_intended_state_renders_the_same_lines_as_netbox(self):
        device = EXAMPLES["access-01"]
        spec = intent.resolve(device, ROOT / "examples/intent/policy.yml", INTENT)
        running = "\n".join(
            [
                "enable secret 9 $9$abc",
                "username admin privilege 15 secret 9 $9$def",
                "snmp-server community private RW",
                "ip name-server 192.0.2.20 192.0.2.21",
                *[
                    line
                    for line in spec["rendered"].splitlines()
                    if not line.startswith("ip name-server")
                ],
                "interface GigabitEthernet1/0/24",
                " description uplink",
                " switchport mode trunk",
                "interface Vlan1",
                " ip address 10.0.0.1 255.255.255.0",
                "tacacs server main",
                " key 7 0822455D0A16",
                "",
            ]
        )
        cfg = observed.render(device, observed.managed(device, running), INTENT)
        self.assertEqual(cfg, spec["rendered"] + "\n")
        for word in ("secret", "community", "key 7", "Vlan1", "uplink"):
            self.assertNotIn(word, cfg)

    def test_unparsed_or_qualified_lines_are_left_out_not_guessed(self):
        device = EXAMPLES["access-01"]
        running = "\n".join(
            [
                "hostname access-01",
                "ntp server vrf MGMT 192.0.2.9",
                "ntp server 192.0.2.10 prefer",
                "ip name-server vrf MGMT 192.0.2.20",
                "logging host 192.0.2.30 vrf MGMT",
                "interface GigabitEthernet1/0/3",
                "",
            ]
        )
        values = observed.managed(device, running)
        self.assertEqual(values["ntp"], ["192.0.2.10"])
        self.assertNotIn("dns", values)
        self.assertNotIn("logging", values)
        self.assertEqual(values["interfaces"], {"GigabitEthernet1/0/3": {}})

    def test_an_unchanged_state_adds_no_commit(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            remote, seed = Path(tmp, "remote.git"), Path(tmp, "seed")
            git(tmp, "init", "-q", "--bare", str(remote))
            git(tmp, "init", "-q", str(seed))
            (seed / "README.md").write_text("observed\n", encoding="utf-8")
            git(seed, "add", "README.md")
            git(seed, "commit", "-q", "-m", "init")
            git(seed, "push", "-q", str(remote), "HEAD:refs/heads/main")
            text = (ROOT / "lab/devices/configs/lab-sw1.cfg").read_text(encoding="utf-8")
            content = observed.files(LAB["lab-sw1"], text, FACTS, "a" * 40, INTENT)
            first = observed._commit(str(remote), LAB["lab-sw1"], content)
            self.assertEqual(observed._commit(str(remote), LAB["lab-sw1"], content), first)
            self.assertEqual(git(remote, "rev-list", "--count", "main"), "2")
            facts = yaml.safe_load(git(remote, "show", "main:facts/lab-sw1.yml"))
            self.assertEqual((facts["serial"], facts["archive"]), ("LABSW1000001", "a" * 40))


class ChangeReview(unittest.TestCase):
    """A repository with inventory, a base commit and a pull-request commit, plus an observed-state clone."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        self.repo, self.obs = self.tmp / "repo", self.tmp / "observed"
        for path in (self.repo, self.obs):
            path.mkdir()
            git(path, "init", "-q")
        (self.repo / "inventory").mkdir()
        (self.repo / "changes").mkdir()
        (self.repo / "inventory/devices.yml").write_text(
            (ROOT / "inventory/devices.yml").read_text(encoding="utf-8"), encoding="utf-8"
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        git(self.repo, "branch", "base")
        cwd = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def observe(self, description, serial="LABSW1000001"):
        (self.obs / "configs").mkdir(exist_ok=True)
        (self.obs / "facts").mkdir(exist_ok=True)
        lines = ["hostname lab-sw1", "interface Ethernet2"]
        lines += [f" description {description}"] if description else []
        (self.obs / "configs/lab-sw1.cfg").write_text("\n".join(lines) + "\n", encoding="utf-8")
        facts = {"device": "lab-sw1", "serial": serial, "checked": "2026-12-22"}
        (self.obs / "facts/lab-sw1.yml").write_text(yaml.safe_dump(facts), encoding="utf-8")
        git(self.obs, "add", ".")
        git(self.obs, "commit", "-q", "-m", "observed", "--allow-empty")

    def propose(self, before, after, name="CHG-9"):
        change = {
            "ticket": name,
            "device": "lab-sw1",
            "interface": "Ethernet2",
            "serial": "LABSW1000001",
            "before": before,
            "after": after,
        }
        (self.repo / f"changes/{name}.yml").write_text(yaml.safe_dump(change), encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", name)

    def report(self):
        return review.report("base", self.obs, Path("inventory/devices.yml"))

    def test_matching_change_shows_current_value_lines_and_rollback(self):
        self.observe("lab-users access port")
        self.propose("lab-users access port", "lab users CHG-9")
        text, failed = self.report()
        self.assertFalse(failed, text)
        self.assertIn("| On the switch", text)
        self.assertIn("`lab-users access port` |", text)
        self.assertIn("interface Ethernet2\n description lab users CHG-9", text)
        self.assertIn("Rollback:\n```\ninterface Ethernet2\n description lab-users access port", text)

    def test_switch_that_no_longer_has_before_fails_the_review(self):
        self.observe("changed by hand")
        self.propose("lab-users access port", "lab users CHG-9")
        text, failed = self.report()
        self.assertTrue(failed)
        self.assertIn("has `changed by hand` now, not `before` `lab-users access port`", text)

    def test_other_hardware_or_missing_state_fails_the_review(self):
        self.propose("", "lab users CHG-9")
        text, failed = self.report()
        self.assertTrue(failed)
        self.assertIn("no observed state for lab-sw1", text)
        self.observe("", serial="OTHER")
        text, failed = self.report()
        self.assertTrue(failed)
        self.assertIn("reports serial `OTHER`", text)

    def test_removing_a_description_and_an_already_applied_change(self):
        self.observe("other")
        self.propose("old", "")
        text, failed = self.report()
        self.assertTrue(failed)
        self.observe("old")
        text, failed = self.report()
        self.assertFalse(failed, text)
        self.assertIn("interface Ethernet2\n no description", text)
        self.observe("")
        text, failed = self.report()
        self.assertFalse(failed, text)
        self.assertIn("already in place", text)

    def test_invalid_change_and_unrelated_pull_request(self):
        text, failed = self.report()
        self.assertFalse(failed)
        self.assertIn("No file under `changes/`", text)
        self.observe("x")
        self.propose("x", "bad\nline")
        text, failed = self.report()
        self.assertTrue(failed)
        self.assertIn("invalid change file", text)


class BranchProtection(unittest.TestCase):
    def test_plan_creates_missing_rules_and_patches_only_changed_fields(self):
        existing = {
            "/repos/network/blueprint/branch_protections": [
                {"rule_name": "main", "enable_push": True, "required_approvals": 0, "other": 1},
                {"rule_name": "release", "enable_push": False},
            ],
            "/repos/network/observed-state/branch_protections": [],
        }
        doc = {
            "network/blueprint": {"main": {"enable_push": False, "required_approvals": 0}},
            "network/observed-state": {"main": {"push_whitelist_deploy_keys": True}},
        }
        calls, notes = gitea.plan(doc, get=lambda method, path: existing[path])
        self.assertEqual(
            calls,
            [
                ("PATCH", "/repos/network/blueprint/branch_protections/main", {"enable_push": False}),
                (
                    "POST",
                    "/repos/network/observed-state/branch_protections",
                    {"rule_name": "main", "push_whitelist_deploy_keys": True},
                ),
            ],
        )
        self.assertEqual(notes, ["network/blueprint: rule release is not in branches.yml (left as is)"])

    def test_the_repository_file_requires_both_checks_to_merge_into_main(self):
        rule = gitea.load()["network/blueprint"]["main"]
        self.assertFalse(rule["enable_push"])
        self.assertEqual(
            set(rule["status_check_contexts"]),
            {"offline-acceptance / acceptance (pull_request)", "change-review / review (pull_request)"},
        )
        for name, job in (("offline-acceptance", "acceptance"), ("change-review", "review")):
            workflow = next(
                yaml.safe_load(p.read_text(encoding="utf-8"))
                for p in (ROOT / ".gitea/workflows").glob("*.yml")
                if yaml.safe_load(p.read_text(encoding="utf-8"))["name"] == name
            )
            self.assertIn(job, workflow["jobs"])
            self.assertEqual(workflow["jobs"][job]["runs-on"], "netops-ci")
            self.assertFalse(any("uses" in step for step in workflow["jobs"][job]["steps"]))

    def test_unknown_fields_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "b.yml")
            path.write_text(
                yaml.safe_dump({"a/b": {"main": {"enable_force_push": True}}}), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "unsupported field"):
                gitea.load(path)


if __name__ == "__main__":
    unittest.main()
