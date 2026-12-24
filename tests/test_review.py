"""Observed state (netops.observed), the configuration standard it is compared with, and branch protection
(tools.gitea)."""

import difflib
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from jinja2 import FileSystemLoader
from jinja2.sandbox import SandboxedEnvironment
from test_intent import Rows, port

from netops import backup, observed, sections
from netops_inventory.model import Facts, inventory
from tools import gitea

ROOT = Path(__file__).resolve().parents[1]
# A fixed copy of a standard for the tests of the comparison itself, so that a company can change standards/ freely.
EXAMPLE = Path(__file__).parent / "example"
LAB = {d.name: d for d in inventory(ROOT / "lab/devices/inventory.yml")}
FACTS = Facts("vEOS", "LABSW1000001", "4.23.2.1F")
# A vEOS running configuration as Oxidized hands it over after its EOS secret filters (oxidized-sanitize eos).
SANITIZED = """! Command: show running-config
! device: lab-sw1 (vEOS, EOS-4.23.2.1F)
!
hostname lab-sw1
ip name-server vrf default 192.0.2.20
ip name-server vrf default 192.0.2.21
!
snmp-server contact network-lab
snmp-server location lab rack 1
snmp-server community <configuration removed>
!
spanning-tree mode mstp
!
tacacs-server host 192.0.2.40 key 7 <secret hidden>
!
username admin privilege 15 role network-admin secret sha512 <secret hidden>
!
vlan 10
   name lab-users
!
vlan 20
   name lab-servers
!
interface Ethernet1
   description lab-sw2 Ethernet1
   switchport mode trunk
!
interface Ethernet2
   description lab-users access port
   switchport access vlan 10
!
ip access-list standard SNMP-ACL
   10 permit host 192.0.2.50
   20 permit host 192.0.2.51
   30 deny any log
!
ntp server 192.0.2.10
ntp server 192.0.2.11
!
logging host 192.0.2.30 514
!
banner login
Authorized access only. Activity is logged.
EOF
!
end
"""


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class ObservedState(unittest.TestCase):
    def test_an_unchanged_state_adds_no_commit_and_stale_device_files_go(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            remote, seed = Path(tmp, "remote.git"), Path(tmp, "seed")
            git(tmp, "init", "-q", "--bare", str(remote))
            git(tmp, "init", "-q", str(seed))
            (seed / "README.md").write_text("observed\n", encoding="utf-8")
            (seed / "retired").mkdir()
            for name in ("lab-sw1", "lab-sw10"):
                (seed / f"retired/{name}.cfg").write_text("old layout\n", encoding="utf-8")
            git(seed, "add", ".")
            git(seed, "commit", "-q", "-m", "init")
            git(seed, "push", "-q", str(remote), "HEAD:refs/heads/main")
            content = observed.files(LAB["lab-sw1"], SANITIZED, FACTS, "a" * 40, ROOT / "standards")
            first = observed.publish(str(remote), LAB["lab-sw1"], content)
            self.assertEqual(observed.publish(str(remote), LAB["lab-sw1"], content), first)
            self.assertEqual(git(remote, "rev-list", "--count", "main"), "2")
            facts = yaml.safe_load(git(remote, "show", "main:facts/lab-sw1.yml"))
            self.assertEqual((facts["serial"], facts["archive"]), ("LABSW1000001", "a" * 40))
            # Only lab-sw1's file from the old layout is removed; lab-sw10 is another device.
            self.assertEqual(
                git(remote, "ls-tree", "--name-only", "main", "retired/"), "retired/lab-sw10.cfg"
            )

    def test_a_writer_that_lost_the_race_adds_its_commit_to_the_winners(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            remote, seed = Path(tmp, "remote.git"), Path(tmp, "seed")
            git(tmp, "init", "-q", "--bare", str(remote))
            git(tmp, "init", "-q", str(seed))
            git(seed, "commit", "-q", "--allow-empty", "-m", "init")
            git(seed, "push", "-q", str(remote), "HEAD:refs/heads/main")
            real, raced = backup.archive_git, []

            def meanwhile(directory, *args, **options):
                if args[0] == "push" and not raced:
                    raced.append(1)
                    backup.commit(str(remote), {"b": b"2"}, "b", author="B")
                return real(directory, *args, **options)

            with patch.object(backup, "archive_git", meanwhile):
                made = backup.commit(str(remote), {"a": b"1"}, "a", author="A")
            self.assertEqual(git(remote, "rev-parse", "main"), made)
            self.assertEqual(git(remote, "ls-tree", "--name-only", "main").split(), ["a", "b"])


def merge(base, overlay):
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = value


# lab-sw1's NetBox data behind the vlans and interfaces blocks of SANITIZED.
LAB_SW1_VLANS = ((10, "lab-users"), (20, "lab-servers"))
LAB_SW1_PORTS = (
    port("Ethernet1", "lab-sw2 Ethernet1", mode="tagged-all"),
    port("Ethernet2", "lab-users access port", mode="access", untagged=10),
)


def rendered_standard(name, platform, site, device_type=None, interfaces=(), vlans=(), root=EXAMPLE):
    """What NetBox renders for a device: standards/root.j2 with the config contexts of standards/netbox.yml that
    apply to it, merged lightest first (NetBox's deep merge: mappings merge, everything else is replaced), and the
    device's NetBox ports and site VLANs."""
    doc = yaml.safe_load((root / "standards/netbox.yml").read_text(encoding="utf-8"))
    facts = {"platforms": platform, "sites": site, "device_types": device_type}
    context = {}
    for entry in sorted(doc["contexts"], key=lambda c: c["weight"]):
        if all(facts.get(key) in entry[key] for key in facts if key in entry):
            merge(context, yaml.safe_load((root / entry["file"]).read_text(encoding="utf-8")))
    env = SandboxedEnvironment(loader=FileSystemLoader(str(root)))
    env.filters["vlan_list"] = sections.vlan_list
    device = SimpleNamespace(
        name=name,
        interfaces=Rows(interfaces),
        site=SimpleNamespace(vlans=Rows(SimpleNamespace(vid=v, name=n) for v, n in vlans)),
    )
    return env.get_template("standards/root.j2").render(device=device, **context)


def scope(text, platform, root=EXAMPLE):
    standard = yaml.safe_load(
        (root / f"standards/platforms/{platform}.yml").read_text(encoding="utf-8")
    )
    return observed.standard_scope(text, standard["standard"])


class OwnStandard(unittest.TestCase):
    """standards/ itself, whatever values and configlets it has."""

    PORTS = {"eos": "Ethernet", "ios": "GigabitEthernet1/0/"}

    def test_every_device_can_meet_it(self):
        """What it renders compares equal to itself: no line is rendered that the comparison would not look at, and the
        blocks are in the order they are compared in."""
        doc = yaml.safe_load((ROOT / "standards/netbox.yml").read_text(encoding="utf-8"))
        sites = {site for entry in doc["contexts"] for site in entry.get("sites", [])} | {"any-site"}
        for platform in doc["platforms"]:
            models = {None} | {
                model
                for entry in doc["contexts"]
                if f"/configlets/{platform}/" in (ROOT / entry["file"]).read_text(encoding="utf-8")
                for model in entry.get("device_types", [])
            }
            ports = [
                port(self.PORTS.get(platform, "Ethernet") + "1", "a user", mode="access", untagged=10),
                port(self.PORTS.get(platform, "Ethernet") + "2", "a switch", mode="tagged-all"),
            ]
            for site in sorted(sites):
                for model in sorted(models, key=str):
                    with self.subTest(platform=platform, site=site, model=model):
                        text = rendered_standard(
                            "switch-1", platform, site, model, ports, [(10, "users")], root=ROOT
                        )
                        self.assertIn("switch-1", text)
                        self.assertEqual(scope(text, platform, root=ROOT), text)


class ConfigurationStandard(unittest.TestCase):
    """A standard rendered the way NetBox does, against the observed standard/<device>.cfg (netbox-config-diff)."""

    def lab_sw1(self):
        return rendered_standard("lab-sw1", "eos", "lab", interfaces=LAB_SW1_PORTS, vlans=LAB_SW1_VLANS)

    def test_a_switch_that_meets_the_standard_compares_equal(self):
        self.assertEqual(self.lab_sw1(), scope(SANITIZED, "eos"))

    def test_a_deviation_is_exactly_the_differing_lines(self):
        drifted = SANITIZED.replace("ntp server 192.0.2.11\n", "").replace("lab rack 1", "lab rack 9")
        diff = [
            line
            for line in difflib.unified_diff(
                scope(drifted, "eos").splitlines(),
                self.lab_sw1().splitlines(),
                lineterm="",
            )
            if line[:1] in "+-" and line[:3] not in ("+++", "---")
        ]
        self.assertEqual(
            sorted(diff),
            [
                "+ntp server 192.0.2.11",
                "+snmp-server location lab rack 1",
                "-snmp-server location lab rack 9",
            ],
        )

    def test_a_missing_or_widened_snmp_acl_is_out_of_standard(self):
        acl = "ip access-list standard SNMP-ACL\n   10 permit host 192.0.2.50\n   20 permit host 192.0.2.51\n"
        cases = {
            "missing": (SANITIZED.replace(acl + "   30 deny any log\n", ""), 4),
            "extra host": (SANITIZED.replace(acl, acl + "   25 permit host 198.51.100.9\n"), 1),
        }
        for label, (running, changed) in cases.items():
            with self.subTest(case=label):
                diff = [
                    line
                    for line in difflib.unified_diff(
                        scope(running, "eos").splitlines(), self.lab_sw1().splitlines(), lineterm=""
                    )
                    if line[:1] in "+-" and line[:3] not in ("+++", "---")
                ]
                self.assertEqual(len(diff), changed)
                self.assertTrue(
                    all("SNMP-ACL" in line or "permit" in line or "deny" in line for line in diff)
                )

    def test_lines_outside_the_standard_and_redacted_keys_are_not_compared(self):
        text = scope(SANITIZED, "eos")
        for line in ("spanning-tree", "username", "community", "<secret hidden>", "!"):
            self.assertNotIn(line, text)
        self.assertIn(
            "interface Ethernet1\n   description lab-sw2 Ethernet1\n   switchport mode trunk\n", text
        )
        self.assertIn("tacacs-server host 192.0.2.40\n", text)
        self.assertIn("banner login\nAuthorized access only. Activity is logged.\nEOF\n", text)

    def test_ios_banner_and_a_model_specific_configlet(self):
        running = "\n".join(
            [
                "hostname access-02",
                "snmp-server location HQ",
                "snmp-server contact network-lab",
                "banner login ^C",
                "Authorized access only. Activity is logged.",
                "^C",
                "line vty 0 4",
                " transport input ssh",
                "",
            ]
        )
        owned = scope(running, "ios")
        self.assertIn("banner login ^C\nAuthorized access only. Activity is logged.\n^C\n", owned)
        self.assertNotIn("line vty", owned)
        generic = rendered_standard("access-02", "ios", "hq")
        c2960x = rendered_standard("access-02", "ios", "hq", "ws-c2960x-48fpd-l")
        self.assertNotIn("chassis-id", generic)
        self.assertIn("snmp-server chassis-id access-02\n", c2960x)

    def test_unredacted_secrets_stop_the_publish(self):
        self.assertEqual(observed.leftover_secrets(SANITIZED), [])
        leaks = [
            "username admin secret sha512 $6$salt$hash",
            "tacacs-server host 192.0.2.40 key 7 0822455D0A16",
            "snmp-server community public ro",
            "username ops password 0 Welcome1",
        ]
        for leak in leaks:
            with self.subTest(leak=leak):
                text = SANITIZED.replace("spanning-tree mode mstp", leak)
                self.assertEqual(observed.leftover_secrets(text), [12])
                with self.assertRaisesRegex(ValueError, "still look like secrets"):
                    observed.files(LAB["lab-sw1"], text, FACTS, "a" * 40, ROOT / "standards")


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

    def test_every_required_check_is_a_workflow_on_the_own_runner(self):
        rule = gitea.load()["network/blueprint"]["main"]
        self.assertFalse(rule["enable_push"])
        self.assertEqual(
            rule["status_check_contexts"], ["offline-acceptance / acceptance (pull_request)"]
        )
        workflows = {
            doc["name"]: doc
            for doc in (
                yaml.safe_load(p.read_text(encoding="utf-8"))
                for p in (ROOT / ".gitea/workflows").glob("*.yml")
            )
        }
        for context in rule["status_check_contexts"]:
            name, job = context.split(" (")[0].split(" / ")
            self.assertIn(job, workflows[name]["jobs"])
            self.assertEqual(workflows[name]["jobs"][job]["runs-on"], "netops-ci")
            self.assertFalse(any("uses" in step for step in workflows[name]["jobs"][job]["steps"]))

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
