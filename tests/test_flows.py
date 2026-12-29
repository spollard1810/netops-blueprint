"""Node-RED without Node-RED: what the setup keeps of its logins, what the first flows do and what the image is built from.
How the running service treats people, logins and Gitea is in lab/flows_check.sh."""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from tools.setup import flows

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "deploy/compose/nodered"
SERVICES = ROOT / "deploy/compose/services"
SERVICE = yaml.safe_load((SERVICES / "nodered.yaml").read_text(encoding="utf-8"))["services"][
    "node-red"
]
FIRST = json.loads((ROOT / "examples/flows.json").read_text(encoding="utf-8"))
# What `netops.action` in a flow takes; the block in the palette offers the same.
MAY = json.loads(re.search(r"const ACTIONS = (\[.*?\])", (IMAGE / "netops.js").read_text("utf-8"))[1])


class Kept(dict):
    """compose.env."""

    def __init__(self, order):
        super().__init__(COMPOSE_PROFILES="git,netbox")
        self.order = order

    def get(self, key):
        return super().get(key, "")

    def set(self, **values):
        self.order.append(f"kept {', '.join(sorted(values))}")
        self.update(values)


class Server:
    """Gitea or NetBox: the tokens that netops-flows has there, {number: what the list shows of it}."""

    def __init__(self):
        self.tokens, self.made = {}, 0

    def new(self):
        self.made += 1
        self.tokens[self.made] = f"token{self.made:03}"
        return self.tokens[self.made]

    def call(self, method, path, body=None, missing=False):
        if method == "DELETE":
            return self.tokens.pop(int(path.strip("/").rsplit("/", 1)[1]))
        if path.startswith("users/tokens/"):
            assert "user=netops-flows" in path, "somebody else's tokens"
            return {"results": [{"id": number, "key": name} for number, name in self.tokens.items()]}
        assert path.startswith("/users/netops-flows/tokens"), path
        return [{"id": number, "token_last_eight": name} for number, name in self.tokens.items()]


class Logins(unittest.TestCase):
    def setUp(self):
        self.order = []
        self.kept, self.git, self.inventory = Kept(self.order), Server(), Server()
        self.logins = {"gitea-token-admin": "x"}
        for name, value in {
            "settings": self.kept,
            "stored": lambda name: self.logins.get(name, ""),
            "password": lambda name: "x",
            "run": lambda *command: self.logins.update({"semaphore-token-flows": "sem"}),
            "Http": lambda *_: self.git,
            "netbox": lambda: self.inventory,
            "_gitea_token": lambda *_: self.git.new(),
            "_netbox_token": lambda *_, write: f"nbt_{self.inventory.new()}.secret",
            "_allowed": lambda say: self.order.append("rights"),
            "_repository": lambda: self.order.append("repository"),
            "reviewed": lambda name: self.order.append(name) or "",
            "inventory": lambda: None,
            "_start": lambda verb: self.order.append(verb),
            "web": lambda name: name,
            "print": lambda *_, **__: None,
        }.items():
            self.enterContext(patch.object(flows, name, value, create=name == "print"))

    def left(self):
        return list(self.git.tokens.values()), list(self.inventory.tokens.values())

    def test_no_token_stays_that_nobody_has(self):
        for server in (self.git, self.git, self.inventory):  # from runs that stopped too early
            server.new()
        flows.on()
        first = dict(self.kept)
        self.assertEqual(self.left(), (["token003"], ["token002"]))
        self.assertEqual(first["FLOWS_GIT_TOKEN"], "token003")
        self.assertEqual(first["FLOWS_NETBOX_TOKEN"], "nbt_token002.secret")
        self.assertEqual(first["FLOWS_SEMAPHORE_TOKEN"], "sem")
        for server in (self.git, self.inventory):
            server.new()
        flows.on()
        self.assertEqual(dict(self.kept), first, "what works stays")
        self.assertEqual(self.left(), (["token003"], ["token002"]))

    def test_a_token_that_was_deleted_is_made_again(self):
        flows.on()
        self.git.tokens, self.inventory.tokens = {}, {}
        flows.on()
        self.assertEqual(self.left(), (["token002"], ["token002"]))
        self.assertEqual(self.kept["FLOWS_GIT_TOKEN"], "token002")
        self.assertEqual(self.kept["FLOWS_NETBOX_TOKEN"], "nbt_token002.secret")

    def test_a_run_that_stops_keeps_what_it_made(self):
        """NetBox does not answer after Gitea made its token: the next run goes on with that one."""
        with patch.object(flows, "_netbox_token", side_effect=flows.Stopped("NetBox: 502")):
            self.assertRaises(flows.Stopped, flows.on)
        self.assertEqual(self.kept["FLOWS_GIT_TOKEN"], *self.git.tokens.values())
        self.assertNotIn("up", self.order)

    def test_nothing_gets_a_login_before_somebody_approved_and_main_is_protected(self):
        flows.on()
        first = self.order.index("kept FLOWS_GIT_TOKEN")
        for before in ("rights", "repository", "gitea-objects.sh"):
            self.assertLess(self.order.index(before), first, before)
        self.assertEqual(self.order[-1], "up")
        self.assertEqual(self.kept["COMPOSE_PROFILES"], "git,netbox,flows")


class FirstFlows(unittest.TestCase):
    """examples/flows.json, which a new network/flows starts with."""

    def test_every_wire_ends_at_a_block(self):
        blocks = {one["id"]: one for one in FIRST}
        self.assertEqual(len(blocks), len(FIRST), "an ID twice")
        for one in FIRST:
            self.assertIn(one.get("z", one["id"]), blocks, one["id"])
            ends = [end for way in one.get("wires", []) for end in way]
            ends += [
                end["id"]
                for side in ("in", "out")
                for way in one.get(side) or []
                for end in way["wires"]
            ]
            for end in ends:
                self.assertIn(end, blocks, one["id"])
            if one["type"].startswith("subflow:"):
                self.assertIn(one["type"].partition(":")[2], blocks)

    def test_they_change_nothing_by_themselves(self):
        block = next(one for one in FIRST if one["type"] == "subflow")
        setting = next(one for one in block["env"] if one["name"] == "action")
        offered = [option["v"] for option in setting["ui"]["opts"]["opts"]]
        self.assertEqual(setting["value"], "preview")
        self.assertEqual(sorted(offered), sorted(["preview", *MAY]))
        used = [one for one in FIRST if one["type"] == f"subflow:{block['id']}"]
        self.assertTrue(used)
        for one in used:
            self.assertEqual(
                [row["value"] for row in one["env"] if row["name"] == "action"], ["preview"]
            )
        # A description belongs to NetBox: no block here writes one, or reads the text for it.
        self.assertNotRegex(json.dumps(FIRST), r"port_description|payload\.text|suggestion")

    def test_a_flow_starts_only_port_actions(self):
        self.assertEqual(MAY, ["port_show", "port_bounce"])
        jobs = yaml.safe_load((ROOT / "automation/catalog.yml").read_text(encoding="utf-8"))["jobs"]
        for name in MAY:
            self.assertEqual(jobs[name]["approval"], "port-rules")


class Image(unittest.TestCase):
    def test_every_package_is_the_reviewed_one(self):
        wanted = json.loads((IMAGE / "package.json").read_text(encoding="utf-8"))
        lock = json.loads((IMAGE / "package-lock.json").read_text(encoding="utf-8"))
        packages = dict(lock["packages"])
        self.assertEqual(packages.pop("")["dependencies"], wanted["dependencies"])
        for name, version in wanted["dependencies"].items():
            self.assertRegex(version, r"^\d+\.\d+\.\d+$", name)
            self.assertEqual(packages[f"node_modules/{name}"]["version"], version)
        for name, one in packages.items():
            self.assertTrue(one.get("inBundle") or one["integrity"].startswith("sha512-"), name)
            self.assertTrue(
                one.get("inBundle") or one["resolved"].startswith("https://registry.npmjs.org/"), name
            )
        build = (IMAGE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("npm ci ", build)
        self.assertNotRegex(build, r"npm (install|i|add) ")

    def test_no_login_stays_where_a_flow_can_read_it(self):
        """start.sh with a `node` that writes down what it got, and what the first process of the container has."""
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        node = folder / "node"
        node.write_text("#!/bin/sh\ncat <&3 > own; env > left; cat /proc/$PPID/environ >> left\n")
        node.chmod(0o755)
        # The proxy is from services/base.yaml, and its address may hold a login.
        names = {*SERVICE["environment"], "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"}
        given = {name: f"value-of-{name}." for name in names}
        path = f"{folder}:{os.environ['PATH']}"
        start = ["sh", IMAGE / "start.sh"]
        subprocess.run(start, cwd=folder, env=given | {"PATH": path}, check=True, timeout=30)
        own, left = ((folder / name).read_text() for name in ("own", "left"))
        for_flows = {name for name in names if name.startswith("ALERT_")}  # the mail server, addresses
        for name in for_flows | {"HOME", "NODE_EXTRA_CA_CERTS"}:
            self.assertIn(given[name], left)
        for name in names - for_flows - {"HOME", "NODE_EXTRA_CA_CERTS"}:
            self.assertNotIn(given[name], left)
            self.assertIn(f"{name}={given[name]}", own.splitlines())

    def test_docker_adds_no_first_process(self):
        self.assertNotIn("init", SERVICE, "it would keep the logins in its environment")

    def test_a_name_in_gitea_stays_with_its_owner(self):
        """Who signs in with it gets what automation/access.yml gives that name, taken or still free in Gitea."""
        gitea = yaml.safe_load((SERVICES / "gitea.yaml").read_text(encoding="utf-8"))
        kept = gitea["services"]["gitea"]["environment"]["GITEA__admin__USER_DISABLED_FEATURES"]
        self.assertIn("change_username", kept)

    def test_it_reaches_only_what_flows_talk_to(self):
        """Gitea keeps the flows, Semaphore and NetBox answer, the others send something. No database, no runner."""
        self.assertEqual(SERVICE["networks"], ["flows"])
        self.assertNotIn("ports", SERVICE)
        there = set()
        for file in SERVICES.glob("*.yaml"):
            services = yaml.safe_load(file.read_text(encoding="utf-8"))["services"]
            there |= {
                name for name, service in services.items() if "flows" in service.get("networks", [])
            }
        # `scripts` too: "Refresh endpoints" runs there and tells the flows what it found.
        with_it = {"gitea", "semaphore", "netbox", "worker", "scripts", "syslog", "caddy"}
        self.assertEqual(there, {"node-red", *with_it})


if __name__ == "__main__":
    unittest.main()
