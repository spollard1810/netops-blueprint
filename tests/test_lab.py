"""What the lab's own parts promise: its scripts touch nothing but a lab, and its simulated systems answer like the real ones."""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
import yaml
from jsonschema import Draft202012Validator

from connectors.solarwinds import connector as solarwinds
from lab import okta, release_review, write_check
from lab.swis import simulator
from netops_inventory import approval, onboard
from tools import access
from tools.setup import okta as handoff

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTree(unittest.TestCase):
    def test_the_write_check_needs_no_folder_that_a_release_leaves_out(self):
        left_out = set(re.findall(r"':!([^']+)'", (ROOT / "automation/release-tree.sh").read_text()))
        self.assertIn("inventory", left_out)
        self.assertEqual(left_out & set(write_check.CODE), set())


class OnlyTheLab(unittest.TestCase):
    def test_other_networks_and_devices_are_strangers(self):
        def found(networks, *devices):
            rows = [dict(zip(("name", "address"), device, strict=True)) for device in devices]
            scope = Path(self.enterContext(tempfile.TemporaryDirectory()), "onboarding.yml")
            scope.write_text(yaml.safe_dump({"management_networks": networks}))
            return release_review.strangers(onboard.networks(scope), rows)

        lab = [
            tuple(row.values())
            for row in yaml.safe_load((ROOT / "lab/devices/inventory.yml").read_text())
        ]
        self.assertEqual(found(["172.31.0.0/24"], *(row[:2] for row in lab)), [])
        self.assertEqual(found(["172.31.0.0/28"], ("lab-sw3", "172.31.0.15")), [])
        self.assertEqual(
            found(
                ["172.31.0.0/24", "10.20.0.0/24"], ("core1", "172.31.0.10"), ("lab-sw1", "172.31.0.12")
            ),
            ["10.20.0.0/24", "core1 172.31.0.10", "lab-sw1 172.31.0.12"],
        )
        self.assertEqual(found(["172.31.0.0/16", "2001:db8::/64"]), ["172.31.0.0/16", "2001:db8::/64"])

    def test_nothing_is_read_before_the_guard(self):
        """Every script that works on a running installation of the lab asks first, before it reads a login."""
        login = re.compile(
            r"\b(?:netbox|Jobs|Vault|gitea)\(\)|lab_\w+_password|netbox-token|setup token"
        )
        # Importing one of these two asks as well.
        asks = re.compile(
            r"^(?:release_review\.(lab|guard)\(\)|from lab\.(?:push|handover)_live import .*|.*-m lab\.release_review)$",
            re.M,
        )
        scripts = [
            path
            for names in ("*_live.py", "*_live.sh", "controller_off.py", "live_setup.py")
            for path in sorted(ROOT.glob(f"lab/{names}"))
        ]
        self.assertGreater(len(scripts), 10)
        for path in scripts:
            text = path.read_text("utf-8")
            first = asks.search(text)
            self.assertTrue(first, path.name)
            # One of these changes a setting and no switch, the other starts the switches: both want a guest without any.
            alone = path.name in ("settings_live.py", "live_setup.py")
            self.assertEqual(first[1] == "guard", alone, path.name)
            code = re.sub(r'\A""".*?"""|^#.*$', lambda m: " " * len(m[0]), text, flags=re.S | re.M)
            used = login.search(code)
            self.assertTrue(used is None or used.start() > first.start(), path.name)

    def test_no_playbook_trusts_an_unknown_switch(self):
        for path in [*ROOT.glob("lab/**/*.yml"), *ROOT.glob("automation/**/*.yml")]:
            text = path.read_text("utf-8")
            self.assertNotRegex(text, r"host_key_checking: *(?:false|no)\b", path)


@unittest.skipUnless(sys.platform.startswith("linux"), "runs on the server")
class TrustOnFirstUse(unittest.TestCase):
    """lab/devices/trust.sh believes whatever key it sees, so it must only ever look at switches that were made here."""

    def test_it_looks_at_nothing_but_this_labs_own_switches(self):
        rows = yaml.safe_load((ROOT / "lab/devices/inventory.yml").read_text("utf-8"))
        ours = [row["address"] for row in rows]
        for running, reached in ((ours, True), (ours[:-1], False), ([], False)):
            folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
            (folder / "lab/devices").mkdir(parents=True)
            for name in ("lab/devices/trust.sh", "lab/devices/inventory.yml"):
                (folder / name).write_bytes((ROOT / name).read_bytes())
            (folder / "bin").mkdir()
            tools = {
                "docker": f"[ $1 != ps ] || echo {'a b' if running else ''}\n"
                f"[ $1 != inspect ] || echo '{' '.join(running)} '\n",
                "ssh-keyscan": 'echo "$*" >> asked\nexit 1\n',
            }
            for name, text in tools.items():
                (folder / "bin" / name).write_text("#!/bin/sh\n" + text)
                (folder / "bin" / name).chmod(0o755)
            done = subprocess.run(
                ["sh", str(folder / "lab/devices/trust.sh")],
                env=os.environ | {"PATH": f"{folder / 'bin'}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
            )
            with self.subTest(running=running):
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual((folder / "asked").exists(), reached)
                wanted = "no SSH answer" if reached else "is no switch of the lab on this host"
                self.assertIn(wanted, done.stderr)
                self.assertFalse((folder / "state/oxidized/secrets/known-hosts").exists())


class SecondPerson(unittest.TestCase):
    def test_the_reviewer_waits_for_the_files_that_change(self):
        """A file that is merged with this text already is in no pull request, so nobody would approve one that names it."""
        merged, reviewing, publish = {"a": "old", "b": "same"}, Mock(return_value=nullcontext()), Mock()
        with patch.multiple(
            release_review,
            merged=merged.__getitem__,
            reviewing=reviewing,
            publish=publish,
            operator=Mock(),
        ):
            release_review.propose({"a": "new", "b": "same"}, "title")
        reviewing.assert_called_once_with({"a": b"new"})
        self.assertEqual(publish.call_args[0][0], {"a": "new", "b": "same"})

    def test_the_labs_two_people_are_two_by_the_platforms_rule(self):
        with tempfile.TemporaryDirectory() as folder:
            listed = Path(folder, "access.yml")
            listed.write_text(
                release_review.with_people((ROOT / "examples/access.yml").read_text("utf-8")), "utf-8"
            )
            self.assertEqual(access.load(listed)["people"], release_review.PEOPLE)
            for approver, why in (("lab-bob-adm", ""), ("lab-alice-adm", "somebody else has to merge")):
                # Not inventory/onboarding.yml: that is the installation's own, and may say something older.
                refusal = approval.refusal(
                    {"lab-alice"}, approver, ROOT / "examples/onboarding.yml", listed
                )
                self.assertRegex(refusal, why or "^$")


class WhatThePagesClaim(unittest.TestCase):
    def test_each_live_proof_is_a_script_that_the_command_runs(self):
        """docs/acceptance.md lists what `sh lab/acceptance.sh live` starts, in that order, and nothing else."""
        text = (ROOT / "lab/acceptance.sh").read_text("utf-8")
        live = text.partition("\n  live)\n")[2].partition(";;")[0]
        starts = re.findall(r"^    step .*(?:proof |sh lab/)(\w+)", live, re.M)
        page = (ROOT / "docs/acceptance.md").read_text("utf-8")
        table = page.partition("\n### On five lab switches\n")[2].partition("\n#")[0]
        self.assertEqual(re.findall(r"^\| \[(\w+)\.(?:py|sh)\]", table, re.M), starts)
        self.assertGreater(len(starts), 8)


class RoutingLab(unittest.TestCase):
    def test_it_opens_no_port_and_joins_no_network_with_a_way_out(self):
        """lab/isolated.yaml on top of the platform's own files, also for a service or network that is added later."""

        class Loader(yaml.SafeLoader):
            """Knows Compose's !reset and !override."""

        def tagged(loader, _, node):
            if isinstance(node, yaml.SequenceNode):
                return loader.construct_sequence(node, deep=True)
            return loader.construct_mapping(node, deep=True)

        Loader.add_multi_constructor("!", tagged)
        text = (ROOT / "lab/isolated.yaml").read_text("utf-8")
        isolated = yaml.load(text, Loader)  # noqa: S506 # a SafeLoader with two tags more
        inside = {name for name, rule in isolated["networks"].items() if rule == {"internal": True}}
        for path in (ROOT / "deploy/compose/services").glob("*.yaml"):
            part = yaml.safe_load(path.read_text("utf-8"))
            for name, service in part["services"].items():
                if service.get("ports"):
                    self.assertEqual(isolated["services"].get(name, {}).get("ports"), [], name)
                for network in service.get("networks") or []:
                    own = (part.get("networks") or {}).get(network) or {}
                    self.assertTrue(network in inside or own == {"internal": True}, (name, network))


class Messages(unittest.TestCase):
    def test_a_time_is_a_real_moment_in_utc(self):
        """jsonschema ignores `format: date-time` without another package, so the pattern has to refuse what is no time."""
        canonical = json.loads((ROOT / "examples/canonical.schema.json").read_text("utf-8"))
        for name in ("contracts.json", "trace.schema.json"):
            schema = json.loads((ROOT / "lab/feedback" / name).read_text("utf-8"))
            time = schema["$defs"]["time"]
            self.assertEqual(time["pattern"], canonical["$defs"]["utc_time"]["pattern"], name)
            for value in ("2028-02-29T00:00:00Z", "2026-12-27T15:00:00.123Z"):
                self.assertTrue(Draft202012Validator(time).is_valid(value), (name, value))
            for value in (
                "Z",
                "yesterdayZ",
                "2026-13-45T99:99:99Z",
                "2026-02-29T00:00:00Z",
                "2026-12-27T15:00:00+00:00",
            ):
                self.assertFalse(Draft202012Validator(time).is_valid(value), (name, value))


class Simulators(unittest.TestCase):
    def swis(self, nodes):
        state, env = self.enterContext(simulator())
        self.enterContext(patch.dict("os.environ", env, clear=True))
        state.nodes = nodes
        return solarwinds.Client()

    def test_solarwinds_gives_only_what_is_asked(self):
        nodes = [
            {"NodeID": number, "Caption": f"sw{number}", "Vendor": "Cisco", "custom": {"City": "Bern"}}
            for number in (1, 2, 3)
        ]
        client = self.swis(nodes)
        text = "SELECT TOP 2 N.NodeID, N.CustomProperties.City AS p0 FROM Orion.Nodes N WHERE N.NodeID > @cursor"
        self.assertEqual(
            client.query(text + " ORDER BY N.NodeID", cursor=0),
            [{"NodeID": 1, "p0": "Bern"}, {"NodeID": 2, "p0": "Bern"}],
        )
        self.assertEqual([row["NodeID"] for row in client.query(text, cursor=0)], [3, 2])
        self.assertEqual(client.query("SELECT NodeID, Location FROM Orion.Nodes")[0]["Location"], None)
        for wrong in ("N.Capton", "N.CustomProperties.Town"):
            with self.assertRaisesRegex(Exception, "400"):
                client.query(f"SELECT TOP 5 {wrong} FROM Orion.Nodes N ORDER BY N.NodeID")

    def test_a_mapped_column_that_is_not_selected_is_missing(self):
        client = self.swis([{"NodeID": 1, "Caption": "sw1", "IPAddress": "192.0.2.1", "Vendor": "x"}])
        self.assertEqual(
            solarwinds.collect_nodes(client.query, ("Caption",)), [{"NodeID": 1, "Caption": "sw1"}]
        )
        with self.assertRaisesRegex(Exception, "400"):
            solarwinds.collect_nodes(client.query, ("Captoin",))


class Okta(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = {"secret": "s", "redirect": "https://netops.example/callback"}
        config = {"issuer": "https://okta.lab", "clients": {"0oa1": self.client}}
        (folder / "config.json").write_text(json.dumps(config))
        (folder / "login").write_text("jdoe@example.com")
        handler = type("Handler", (okta.Okta,), {"folder": folder, "log_message": lambda *_: None})
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}/oauth2/v1"

    def authorize(self, **changes):
        query = {
            "client_id": "0oa1",
            "redirect_uri": self.client["redirect"],
            "response_type": "code",
            "scope": " ".join(handoff.SCOPES),
        } | changes
        answer = requests.get(f"{self.base}/authorize", query, allow_redirects=False, timeout=10)
        return {
            key: value[0] for key, value in parse_qs(urlsplit(answer.headers["Location"]).query).items()
        }

    def token(self, **changes):
        form = {
            "grant_type": "authorization_code",
            "code": self.authorize()["code"],
            "redirect_uri": self.client["redirect"],
        } | changes
        return requests.post(f"{self.base}/token", form, auth=("0oa1", "s"), timeout=10)

    def test_the_id_token_is_thin(self):
        given = self.token().json()
        part = given["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        own = {"iss", "aud", "iat", "exp"}
        self.assertEqual(claims.keys() - own, {"sub", "email", "name", "preferred_username"})
        headers = {"Authorization": "Bearer " + given["access_token"]}
        person = requests.get(f"{self.base}/userinfo", headers=headers, timeout=10).json()
        self.assertLessEqual({"email_verified", "given_name", "family_name"}, person.keys())

    def test_semaphore_reads_only_claims_of_the_thin_token(self):
        """It takes them from the ID token and never asks /userinfo when there is one (its api/login.go)."""
        there = {name for scope in handoff.SCOPES for name in okta.THIN[scope]}
        with (
            patch.object(handoff, "settings") as settings,
            patch.object(handoff, "web", return_value="https://netops.example"),
            patch.object(handoff, "_gitea_source", return_value=""),
            patch.object(handoff, "installed", return_value=()),
            patch.object(handoff, "compose"),
            patch.object(handoff, "sql"),
        ):
            handoff._apply("https://okta.lab", {"semaphore": ("0oa1", "s")}, {})
        stored = json.loads(settings.set.call_args.kwargs["SEMAPHORE_OIDC_PROVIDERS"])["okta"]
        wanted = {stored[f"{name}_claim"] for name in ("username", "name", "email")}
        self.assertLessEqual(wanted, there)

    def test_wrong_requests_are_refused(self):
        self.assertEqual(self.authorize(response_type="token")["error"], "unsupported_response_type")
        self.assertEqual(self.authorize(scope="openid everything")["error"], "invalid_scope")
        for changes, error in (
            ({"grant_type": "password"}, "unsupported_grant_type"),
            ({"code": "made-up"}, "invalid_grant"),
        ):
            answer = self.token(**changes)
            self.assertEqual((answer.status_code, answer.json()["error"]), (400, error))


if __name__ == "__main__":
    unittest.main()
