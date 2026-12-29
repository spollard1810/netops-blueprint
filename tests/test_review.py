"""Observed state (netops.observed), the configuration standard it is compared with, and branch protection
(tools.gitea)."""

import difflib
import re
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from test_intent import Rows, port, render

from netops import backup, catalog, observed, sections, standard
from netops_inventory.model import Facts, inventory
from tools import gitea, standards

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
logging host 192.0.2.50 514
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
            content = observed.files(
                LAB["lab-sw1"], SANITIZED, FACTS, "a" * 40, ROOT / "standards", read=1766000000.7
            )
            first = observed.publish(str(remote), LAB["lab-sw1"], content)
            self.assertEqual(observed.publish(str(remote), LAB["lab-sw1"], content), first)
            self.assertEqual(git(remote, "rev-list", "--count", "main"), "2")
            facts = yaml.safe_load(git(remote, "show", "main:facts/lab-sw1.yml"))
            self.assertEqual((facts["serial"], facts["archive"]), ("LABSW1000001", "a" * 40))
            self.assertEqual(facts["read"], "2025-12-17T19:33:20+00:00")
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


# lab-sw1's NetBox data behind the vlans and interfaces blocks of SANITIZED.
LAB_SW1_VLANS = ((10, "lab-users"), (20, "lab-servers"))
LAB_SW1_PORTS = (
    port("Ethernet1", "lab-sw2 Ethernet1", mode="tagged-all"),
    port("Ethernet2", "lab-users access port", mode="access", untagged=10),
)


def rendered_standard(
    name, platform, site, model="", interfaces=(), vlans=(), root=EXAMPLE, role="access", slug=None
):
    """What NetBox renders for a device. `slug`: the short name of its model in NetBox."""
    device = standard.record(name, platform, site, role, model, interfaces=Rows(interfaces))
    device.site.vlans = Rows(SimpleNamespace(vid=v, name=n) for v, n in vlans)
    return standard.render(root, device, standard.values(root, platform, site, role, slug))


def scope(text, platform, root=EXAMPLE):
    return observed.standard_scope(text, standard.values(root, platform, "none")["standard"])


class OwnStandard(unittest.TestCase):
    """standards/ itself, whatever values and configlets it has."""

    PORTS = {"eos": "Ethernet", "ios": "GigabitEthernet1/0/"}

    def test_every_device_can_meet_it(self):
        """What it renders compares equal to itself: no line is rendered that the comparison would not look at, and the
        blocks are in the order they are compared in."""
        found = standards.load()
        nobody = {"site": "any-site", "role": "any-role", "slug": None}
        places = [nobody] + [  # a switch no file is about, and one for each file
            nobody | {kind: slug}
            for entry in found["contexts"]
            for kind, assigned in {"site": "sites", "role": "roles", "slug": "device_types"}.items()
            for slug in entry.get(assigned, [])
        ]
        for platform in found["platforms"]:
            files = (ROOT / f"standards/configlets/{platform}").glob("*.*.j2")
            models = {""} | {path.name.split(".")[1] for path in files}
            ports = [
                port(self.PORTS.get(platform, "Ethernet") + "1", "a user", mode="access", untagged=10),
                port(self.PORTS.get(platform, "Ethernet") + "2", "a switch", mode="tagged-all"),
            ]
            for place in places:
                for model in sorted(models):
                    with self.subTest(platform=platform, model=model, **place):
                        text = rendered_standard(
                            "switch-1",
                            platform,
                            model=model,
                            interfaces=ports,
                            vlans=[(10, "users")],
                            root=ROOT,
                            **place,
                        )
                        self.assertEqual(scope(text, platform, root=ROOT), text)

    def test_the_example_the_tests_use_is_the_same(self):
        """What the other tests say about tests/example holds for the standard that is shipped. Not where a company has files
        of its own on top (network/settings): the commit that puts them there says so."""
        ours = ["git", "log", "-n1", "--grep=^Settings: ", "--format=%h"]
        if subprocess.run(ours, cwd=ROOT, capture_output=True).stdout.strip():
            return  # not skipped: that counts as failed (automation/validate.sh), and no setting could be merged any more

        def files(folder):
            return {
                path.relative_to(folder).as_posix(): path.read_bytes()
                for path in folder.rglob("*")
                if path.is_file() and path.parent.name != "contexts"
            }

        shipped, example = files(ROOT / "standards"), files(EXAMPLE / "standards")
        self.assertIn("root.j2", shipped)
        differ = [
            name for name in shipped.keys() | example.keys() if shipped.get(name) != example.get(name)
        ]
        self.assertEqual(sorted(differ), [])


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

    def test_lines_outside_the_standard_and_the_scramble_of_a_key_are_not_compared(self):
        text = scope(SANITIZED, "eos")
        for line in ("spanning-tree", "username", "community", "key 7", "interface", "!"):
            self.assertNotIn(line, text)
        self.assertIn("tacacs-server host 192.0.2.40 key <secret hidden>\n", text)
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
        c2960x = rendered_standard("access-02", "ios", "hq", "WS-C2960X-48FPD-L")
        self.assertNotIn("chassis-id", generic)
        self.assertIn("snmp-server chassis-id access-02\n", c2960x)

    def alike(self, running, rendered, platform, name="sw"):
        """Both sides as NetBox compares them (netops_netbox/compliance.py)."""
        switch = sections.comparable(sections.spelled(scope(running, platform), name))
        self.assertEqual(sections.comparable(rendered), switch)

    def test_the_order_of_servers_does_not_count(self):
        """EOS sorts servers, whatever the order they were typed in."""
        rendered = render(
            "eos", "ntp", ntp={"servers": ["ntp.example.org", "192.0.2.11", "192.0.2.10"]}
        )
        printed = "ntp server 192.0.2.10\nntp server 192.0.2.11\nntp server ntp.example.org\n"
        self.alike(printed, rendered, "eos")
        self.assertEqual(rendered.splitlines()[0], "ntp server ntp.example.org", "sent in your order")

    def test_nobody_in_the_access_list_is_no_access_list(self):
        """An empty list says that there is none. One that only denies would keep everything out that polls the switch."""
        for platform in ("ios", "eos"):
            for snmp in ({"allowed": []}, {"allowed": None}, {}):
                with self.subTest(platform=platform, snmp=snmp):
                    self.assertEqual(render(platform, "snmp_acl", snmp=snmp), "")

    def test_the_order_of_an_access_list_counts(self):
        rendered = render("ios", "snmp_acl", snmp={"allowed": ["192.0.2.50", "192.0.2.51"]})
        with self.assertRaises(AssertionError):
            self.alike(rendered.replace("2.50", "2.5").replace("2.51", "2.50"), rendered, "ios")

    def test_a_name_in_another_spelling_is_the_same_name(self):
        """The import makes sw-hq-01 of it, and a backup takes both for the same switch."""
        rendered = render("ios", "hostname")
        rendered += render("ios", "snmp.ws-c2960x", snmp={"contact": "noc"})
        for name, there, same in (
            ("sw-hq-01", "SW-HQ_01", True),
            ("sw-hq-01", "SW-HQ-01.corp.example.org", True),
            ("sw-hq-01", "SW-HQ-02", False),
            ("sw-hq-01", "SW-HQ-011", False),
        ):
            running = f"hostname {there}\nsnmp-server contact noc\nsnmp-server chassis-id {there}\n"
            wanted = rendered.replace("chassis-id sw", f"chassis-id {name}")
            wanted = wanted.replace("hostname sw", f"hostname {name}")
            with self.subTest(there):
                if same:
                    self.alike(running, wanted, "ios", name)
                    continue
                with self.assertRaisesRegex(AssertionError, there):
                    self.alike(running, wanted, "ios", name)

    def test_servers_that_are_reached_in_a_vrf(self):
        """IOS and EOS put the VRF in different places, and EOS sorts by it."""
        here, there = "192.0.2.9", {"address": "192.0.2.10", "vrf": "MGMT"}
        for platform, block, values, printed in (
            ("ios", "ntp", "servers", "ntp server 192.0.2.9\nntp server vrf MGMT 192.0.2.10\n"),
            ("ios", "logging", "hosts", "logging host 192.0.2.9\nlogging host 192.0.2.10 vrf MGMT\n"),
            ("ios", "dns", "servers", "ip name-server 192.0.2.9\nip name-server vrf MGMT 192.0.2.10\n"),
            ("eos", "ntp", "servers", "ntp server 192.0.2.9\nntp server vrf MGMT 192.0.2.10\n"),
            (
                *("eos", "logging", "hosts"),
                "logging vrf MGMT host 192.0.2.10 514\nlogging host 192.0.2.9 514\n",
            ),
            (
                *("eos", "dns", "servers"),
                "ip name-server vrf MGMT 192.0.2.10\nip name-server vrf default 192.0.2.9\n",
            ),
        ):
            with self.subTest(platform=platform, block=block):
                for servers in ([here, there], [there, here]):
                    rendered = render(platform, block, **{block: {values: servers}})
                    self.assertEqual(sorted(rendered.splitlines()), sorted(printed.splitlines()))
                    self.alike(printed, rendered, platform)

    def test_this_platform_gets_the_syslog_too_and_is_named_once(self):
        start = {"server": "192.0.2.50"}
        for hosts, wanted in (
            ([], ["192.0.2.50"]),
            (["192.0.2.30"], ["192.0.2.30", "192.0.2.50"]),
            (["192.0.2.50", "192.0.2.30"], ["192.0.2.50", "192.0.2.30"]),
            ([{"address": "192.0.2.50", "vrf": "MGMT"}], ["192.0.2.50 vrf MGMT"]),
        ):
            with self.subTest(hosts):
                rendered = render("ios", "logging", logging={"hosts": hosts}, start=start)
                self.assertEqual(rendered, "".join(f"logging host {host}\n" for host in wanted))
        self.assertEqual(render("eos", "logging", logging={"hosts": ["192.0.2.30"]}).count("host"), 1)

    def test_a_text_without_a_value_is_no_line(self):
        for platform, name in (("ios", "snmp"), ("ios", "snmp.ws-c2960x"), ("eos", "snmp")):
            with self.subTest(platform=platform, name=name):
                lines = render(platform, name, snmp={"contact": None, "location": ""}).splitlines()
                self.assertEqual(lines, ["snmp-server chassis-id sw"] * ("c2960x" in name))

    def test_every_port_of_the_models_we_ship_is_looked_at_on_both_sides(self):
        """A port one side leaves out would be a change that never arrives, or a line that is always missing."""
        catalysts = r"(?:WS-|Catalyst )?C?(?:2960|3[5678]\d0|4[59]\d\d|6[58]\d\d|9[23456]\d0)"
        for platform, model, known, others in (  # others: no cable of the network is in there
            ("ios", catalysts, 10000, r"StackPort|Stack |Loopback|(?i:AppGig)|.*\.\d+$"),
            ("eos", "", 10000, r"Management|Fabric|Host|Radio|SFP|.*\.\d+$"),
        ):
            owns = standard.values(ROOT, platform, "none")["standard"]["blocks"]["interfaces"]["owns"]
            rows = {
                row["slug"]: row
                for found in catalog.models(ROOT / "catalog", catalog.vendor(platform)).values()
                for row in found
                if re.match(model, row["model"], re.I)
            }
            data, seen = {}, 0
            for row in rows.values():
                for item in row.get("interfaces", []):
                    name = re.sub(r"\{vc_position:(\d+)\}", r"\1", item["name"])
                    if item.get("mgmt_only"):
                        self.assertIsNone(re.match(owns, f"interface {name}"), row["model"])
                        own = sections.OWN_PORT.match(name) or sections.VIRTUAL.match(name)
                        self.assertTrue(own, f"{name} of {row['model']}")
                    else:
                        data[name], seen = row["model"], seen + 1
            for name in ("Ethernet1", "Ethernet49/1", "GigabitEthernet1/0/1", "TwentyFiveGigE1/1/1"):
                data[f"{name}.100"] = "a routed uplink"
            rendered = {
                block[0].split(maxsplit=1)[1]
                for block in sections.blocks(render(platform, "interfaces", map(port, data)))
            }
            with self.subTest(platform):
                self.assertGreater(seen, known, "the library is there")
                for name, example in data.items():
                    owned = bool(re.match(owns, f"interface {name}"))
                    self.assertEqual(owned, name in rendered, f"{name} of {example}")
                    self.assertTrue(owned or re.match(others, name), f"{name} of {example}")

    def test_the_monitor_mode_of_eos_names_the_vlan_of_the_port(self):
        """Without one the switch refuses the line: "Incomplete command" (vEOS 4.23)."""
        for vlan, port_vlan in ((10, 10), (None, 1)):
            one = port("Ethernet2", mode="access", untagged=vlan, template="dot1x-monitor")
            lines = [
                line.strip() for line in render("eos", "interfaces", [one], for_push=True).splitlines()
            ]
            line = f"dot1x authentication failure action traffic allow vlan {port_vlan}"
            self.assertLess(lines.index(line), lines.index("dot1x port-control auto"))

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
        # What the filters are tried with when the image is built, as if they had missed all of it.
        kinds = runpy.run_path(str(ROOT / "deploy/compose/oxidized/sanitize_check.py"))
        self.assertEqual(observed.leftover_secrets(kinds["PLAIN"]), [])
        for line in "".join(kinds[k] for k in ("IOS", "EOS", "NXOS", "AOSCX", "PROCURVE")).splitlines():
            with self.subTest(line=line):
                self.assertEqual(observed.leftover_secrets(line), [1] if "HUSH" in line else [])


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
