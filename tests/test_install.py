"""What setup shows before it changes something that is there, which logins it ends, and what the nightly look reports."""

import ast
import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

from tools.setup import __main__ as command
from tools.setup import address, install, services, upkeep, yours
from tools.setup.services import Stopped, Waiting

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 64
SEMAPHORE = f"""
  # semaphoreui_project_schedule.this["read/new"] will be created
  + resource "semaphoreui_project_schedule" "this" {{
      + name = "new"
    }}

  # semaphoreui_project_template.this["read/ports"] will be updated in-place
  ~ resource "semaphoreui_project_template" "this" {{
      ~ description = "by hand" -> "Ports"
        id          = 4
        # (9 unchanged attributes hidden)
    }}

  # semaphoreui_project_user.this["write/jo"] will be destroyed
  - resource "semaphoreui_project_user" "this" {{
      - role = "manager" -> null
    }}

Plan: 1 to add, 1 to change, 1 to destroy.
Plan sha256: {SHA}
"""


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        self.enterContext(patch.object(services, "STATE", self.state))
        self.enterContext(patch.object(services, "LOG", self.state / "log"))
        self.enterContext(patch.object(services.Settings, "path", self.state / "compose.env"))
        services.Settings.path.write_text("COMPOSE_PROJECT_NAME=x\n", encoding="utf-8")
        self.said = self.enterContext(contextlib.redirect_stdout(io.StringIO()))


class SeenFirst(Case):
    """Something that is there already changes only after somebody saw what."""

    def setUp(self):
        super().setUp()
        self.applied = []
        self.enterContext(patch.object(services, "script", self.script))
        self.enterContext(patch.object(services, "netbox", lambda: SimpleNamespace(call=self.live)))
        self.enterContext(patch.object(services, "gitea", lambda: SimpleNamespace(call=self.live)))
        self.enterContext(patch.object(services, "terminal", lambda: False))
        (self.state / "installed").write_text("x", encoding="utf-8")
        self.plan = ""

    def script(self, name, verb, *digest):
        if verb == "plan":
            return self.plan
        self.applied.append((name, *digest))
        return "Applied\n"

    def live(self, method, path):
        self.assertEqual(method, "GET", "looking changes nothing")
        return {
            "users/permissions/4/": {
                "name": "NetOps - view",
                "enabled": False,
                "groups": [{"id": 2, "name": "g"}],
                "description": "",
            },
            "/repos/network/settings/branch_protections/main": {
                "rule_name": "main",
                "required_approvals": 1,
            },
        }[path]

    def calls(self, *lines):
        self.plan = "\n".join([*lines, f"Plan sha256: {SHA}", ""])

    def test_what_is_only_added_needs_nobody(self):
        self.calls(
            'POST users/permissions/ {"name": "new"}',
            'PATCH users/permissions/4/ {"description": "now it has one", "groups": [2]}',
        )
        services.reviewed("netbox-access.sh")
        self.assertEqual(self.applied, [("netbox-access.sh", SHA)])

    def test_without_a_terminal_it_stops_shows_both_values_and_takes_the_number(self):
        self.calls('PATCH users/permissions/4/ {"enabled": true, "groups": [2, 3]}')
        with self.assertRaises(Stopped) as refused:
            services.reviewed("netbox-access.sh")
        said = str(refused.exception)
        self.assertIn("NetOps - view: enabled false -> true; groups [2] -> [2, 3]", said)
        self.assertEqual(self.applied, [])
        number = said.rsplit("APPROVE=", 1)[1].split()[0]
        with patch.dict(os.environ, APPROVE=f"{'0' * 64},{number}"):
            services.reviewed("netbox-access.sh")
            self.assertEqual(len(self.applied), 1)
            # Another difference is another number.
            self.calls('PATCH users/permissions/4/ {"enabled": true}')
            with self.assertRaises(Stopped):
                services.reviewed("netbox-access.sh")

    def test_a_person_is_asked_and_no_leaves_everything(self):
        self.calls('PATCH /repos/network/settings/branch_protections/main {"required_approvals": 2}')
        for answer, applied in (("", 0), ("n", 0), ("y", 1)):
            with (
                self.subTest(answer),
                patch.object(services, "terminal", lambda: True),
                patch("builtins.input", return_value=answer),
                contextlib.nullcontext() if applied else self.assertRaisesRegex(Stopped, "left as it"),
            ):
                services.reviewed("gitea-objects.sh")
            self.assertEqual(len(self.applied), applied)
        self.assertIn("main: required_approvals 1 -> 2", self.said.getvalue())

    def test_semaphore_shows_what_is_changed_and_removed_not_what_is_added(self):
        found = services.overwritten(SEMAPHORE)
        self.assertEqual(len(found), 2)
        self.assertIn('~ description = "by hand" -> "Ports"', found[0])
        self.assertNotIn("id  ", found[0])
        self.assertEqual(found[1], '# semaphoreui_project_user.this["write/jo"] will be destroyed')

    def test_an_empty_field_that_gets_a_value_needs_no_answer(self):
        filled = SEMAPHORE.replace('"by hand" -> "Ports"', '"" -> "Ports"')
        self.assertNotEqual(filled, SEMAPHORE)
        self.assertEqual(
            services.overwritten(filled),
            ['# semaphoreui_project_user.this["write/jo"] will be destroyed'],
        )

    def test_a_first_installation_asks_nobody(self):
        (self.state / "installed").unlink()
        self.plan = SEMAPHORE
        services.reviewed("semaphore-objects.sh")
        self.assertEqual(self.applied, [("semaphore-objects.sh", SHA)])

    def test_fields_in_netbox_that_somebody_changed_are_shown_too(self):
        rows = [
            {"name": "field new", "before": {"state": "absent"}, "after": {"state": "present"}},
            {"name": "field cam_state", "before": {"label": "Mine"}, "after": {"label": "State"}},
        ]
        packed = base64.b64encode(json.dumps(rows).encode()).decode()
        play = Mock(return_value=f'"msg": "approval={SHA}"\n"msg": "differences={packed}"\n')
        with (
            patch.object(install, "_netbox_play", play),
            patch.object(install, "_settled", return_value=[""]),
            patch.object(install, "_people"),
            patch.object(install, "reviewed"),
        ):
            with self.assertRaisesRegex(Stopped, 'cam_state: label "Mine" -> "State"') as refused:
                install.netbox_objects()
            play.assert_called_once_with()
            number = str(refused.exception).rsplit("APPROVE=", 1)[1].split()[0]
            with patch.dict(os.environ, APPROVE=number):
                install.netbox_objects()
            play.assert_called_with("-e", "approval=" + SHA)

    def test_the_screens_never_ask_on_the_terminal_they_draw_on(self):
        self.enterContext(patch.object(services, "asks", True))
        seen = []
        screen = SimpleNamespace(run=lambda: seen.append(services.asks))
        module = SimpleNamespace(Onboarding=lambda: screen)
        with (
            patch.dict(sys.modules, {"tools.setup.screens": module}),
            patch.object(command, "unfinished", return_value={}),
            patch.object(install, "waits", return_value=False),
        ):
            command.main(["onboard"])
        self.assertEqual(seen, [False])


class Store(services.Vault):
    """OpenBao's answers as its command line gives them."""

    def token(self):
        return "t"


class Vault(Case):
    def answer(self, text):
        return patch.object(services, "inside", lambda *args, **kwargs: text)

    def test_no_answer_is_not_the_same_as_nothing_stored(self):
        store = Store()
        with self.answer('{"data": {"data": {"a": "1"}, "metadata": {}}}'):
            self.assertEqual(store.get("x"), {"a": "1"})
        for text in ("No value found at netops/data/x\n", '{"data": {"data": null, "metadata": {}}}'):
            with self.answer(text):
                self.assertEqual(store.get("x"), {})
        with self.answer("No value found at netops/metadata/x\n"):
            self.assertEqual(store.stored_at("x"), "")
        for text in ("", "Error making API request.\n\nCode: 503. Errors:\n\n* Vault is sealed\n"):
            for ask in (store.get, store.stored_at):
                with self.answer(text), self.assertRaisesRegex(Stopped, "did not say"):
                    ask("x")

    def test_the_administrator_token_ends_with_the_command(self):
        ended = []
        self.enterContext(patch.object(services.Vault, "issued", ("root", 9e9)))
        self.enterContext(
            patch.object(services.Vault, "_as", staticmethod(lambda *args, **more: ended.append(args)))
        )

        def fails(arguments):
            services.Vault.issued = ("root", 9e9)
            raise Stopped("no")

        with patch.object(command, "main", fails):
            command.run(["token"])
            self.assertEqual(ended, [], "whoever asked for it ends it")
            self.assertIn("Stopped: no", command.run(["install"]))
        self.assertEqual(ended, [("root", "token", "revoke", "-self")])
        self.assertEqual(services.Vault.issued, ("", 0.0))
        # Going on without OpenBao is no reason to fail a command that is over.
        with (
            patch.object(services.Vault, "issued", ("root", 9e9)),
            patch.object(services.Vault, "_as", side_effect=Stopped("gone")),
        ):
            services.Vault.end()


class Logins(Case):
    NOW = datetime(2026, 1, 31, 3, tzinfo=UTC)

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(upkeep, "USED", self.state / "used.json"))
        self.there, self.ended, self.set = {}, [], []
        self.enterContext(patch.object(upkeep, "PROJECTS", {"read": "NetOps"}))
        self.enterContext(patch.object(upkeep, "Vault", lambda: SimpleNamespace(bao=self.bao)))
        jobs = SimpleNamespace(set_secret=lambda *args: self.set.append(args))
        self.enterContext(patch.object(upkeep, "Jobs", lambda: jobs))

    def bao(self, *args, data=None):
        path = next(arg for arg in args if arg.startswith("auth/"))
        if args[0] == "list":
            return json.dumps(sorted(self.there))
        if path.endswith("/role-id"):
            return "role"
        if path.endswith("/login"):
            return "token"
        if path.endswith("/secret-id"):
            name = f"made-{len(self.there)}"
            self.there[name] = (self.NOW, 90)
            return json.dumps({"data": {"secret_id": "s-" + name, "secret_id_accessor": name}})
        accessor = args[-1].split("=", 1)[1]
        if path.endswith("/destroy"):
            self.ended.append(accessor)
            return ""
        when, days = self.there[accessor]
        made = when.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
        return json.dumps({"data": {"creation_time": made, "secret_id_ttl": days * 86400}})

    def test_a_replaced_login_ends_an_hour_later_and_a_persons_own_stays(self):
        month = self.NOW - timedelta(days=30)
        self.there = {"old": (month, 90), "older": (month - timedelta(days=30), 90)}
        self.there["by hand"] = (month, 365)
        upkeep.renew()
        self.assertEqual(self.set, [("NetOps", "s-made-3")])
        upkeep.retire(self.NOW + timedelta(minutes=59))
        self.assertEqual(self.ended, [], "a job that starts now may hold the old one")
        self.there["newer by hand"] = (self.NOW + timedelta(minutes=5), 90)
        upkeep.retire(self.NOW + timedelta(minutes=61))
        self.assertEqual(sorted(self.ended), ["old", "older"])

    def test_the_login_in_use_is_missing(self):
        self.there = {"other": (self.NOW, 90)}
        upkeep.USED.write_text('{"read": "gone"}', encoding="utf-8")
        with self.assertRaisesRegex(Stopped, "NetOps use"):
            upkeep.retire(self.NOW)
        self.assertEqual(self.ended, [])

    def test_only_what_setup_made_before_ends_in_gitea(self):
        rows = [
            {"id": 1, "name": "setup-1", "token_last_eight": "aaaaaaaa"},
            {"id": 2, "name": "setup-2", "token_last_eight": "bbbbbbbb"},
            {"id": 3, "name": "mine", "token_last_eight": "cccccccc"},
        ]
        api = Mock()
        api.call.return_value = rows
        with (
            patch.object(install, "Http", return_value=api),
            patch.object(install, "stored", return_value="t"),
        ):
            install._only_token("semaphore", "0000bbbbbbbb\n")
        deleted = [call.args for call in api.call.call_args_list if call.args[0] == "DELETE"]
        self.assertEqual(deleted, [("DELETE", "/users/semaphore/tokens/1")])


class Replaced(Case):
    """What docs/secrets.md says to empty is made again."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(install, "ADMIN", self.state))
        self.enterContext(patch.object(services, "ADMIN", self.state))

    def test_giteas_administrator_token(self):
        token = self.state / "gitea-token-admin"
        made = self.enterContext(patch.object(install, "_gitea_token", return_value="new\n"))
        only = self.enterContext(patch.object(install, "_only_token"))
        for before in (None, "", "kept\n"):
            if before is not None:
                token.write_text(before, encoding="utf-8")
            install._git_admin()
        self.assertEqual(token.read_text(), "kept\n")
        self.assertEqual(made.call_count, 2)
        only.assert_called_with("bootstrap", "new")

    def test_the_token_netbox_reads_gitea_with_is_replaced_once(self):
        """Not again when the run that made the new one was cut off."""
        token = self.state / "gitea-token-observed"
        token.write_text("shown to everybody", encoding="utf-8")
        cut_off, store = [True], {"observed/read": {"token": "shown to everybody"}}

        def script(_):
            if not token.read_text():
                token.write_text(f"new {len(cut_off)}", encoding="utf-8")
            if cut_off:
                cut_off.pop()
                raise Stopped("Ctrl+C")
            return ""

        vault = SimpleNamespace(get=store.get, put=lambda path, **login: store.update({path: login}))
        services.save(self.state / "gitea-token-proposer", "p")
        self.enterContext(patch.object(install, "script", script))
        self.enterContext(patch.object(install, "Vault", lambda: vault))
        self.enterContext(patch.object(install.yours, "tell_jobs"))
        only = self.enterContext(patch.object(install, "_only_token"))
        with self.assertRaises(Stopped):
            install.config_views()
        for _ in range(2):
            install.config_views()
        self.assertEqual(token.read_text(), "new 1")
        self.assertEqual(store["observed/read"]["token"], "new 1")
        only.assert_called_once_with("netops-observer", "new 1")

    def test_the_key_of_the_archive_in_the_file_that_oxidized_has_open(self):
        folder = self.state / "oxidized"
        known = [{"key": "ssh-ed25519 OLD", "title": "backups", "id": 1}]
        known.append({"key": "ssh-ed25519 OTHER", "title": "by hand", "id": 2})
        folder.mkdir()
        for name, text in {"git-key": "", "git-key.pub": "ssh-ed25519 OLD x"}.items():
            (folder / name).write_text(text, encoding="utf-8")
        (folder / "known-hosts").write_text("gitea x\n", encoding="utf-8")
        services.save(self.state / "archive-age.key", "k")
        services.save(self.state / "archive-age.pub", "p")
        services.settings.set(AGE_RECIPIENTS="p")
        inode = (folder / "git-key").stat().st_ino

        def call(method, path, body=None):
            if method == "POST":
                known.append(body)
            if method == "DELETE":
                known[:] = [row for row in known if row["id"] != int(path.rsplit("/", 1)[1])]
            return known

        def keygen(_, *words):  # the check runner has none
            made = Path(words[-1])
            if words[0] == "-y":
                return "ssh-ed25519 NEW"
            made.write_text("PRIVATE KEY", encoding="utf-8")
            Path(f"{made}.pub").write_text("ssh-ed25519 NEW", encoding="utf-8")

        with (
            patch.object(install, "OXIDIZED", folder),
            patch.object(install, "run", keygen),
            patch.object(install, "gitea", lambda: SimpleNamespace(call=call)),
        ):
            install.keys()
            first = (folder / "git-key").read_text()
            install.keys()
        self.assertIn("PRIVATE KEY", first)
        self.assertEqual((folder / "git-key").read_text(), first)
        self.assertEqual((folder / "git-key").stat().st_ino, inode)
        self.assertEqual([row["title"] for row in known], ["by hand", "backups"])
        self.assertIn("NEW", known[1]["key"])

    def test_oxidized_finds_every_key_it_had_when_it_starts(self):
        """It does not start with one that is empty, and what runs in its network then does not either."""
        folder = self.state / "oxidized"
        folder.mkdir()
        made = []
        for observed, wanted in (("", ["git-key"]), ("ssh://x", ["git-key", "observed-key"])):
            made.clear()
            services.settings.set(OBSERVED_REMOTE=observed)
            with (
                patch.object(install, "OXIDIZED", folder),
                patch.object(install, "in_use", return_value=True),
                patch.object(install, "script"),
                patch.object(install, "_deploy_key", lambda name, _, made=made: made.append(name)),
                patch.object(install, "_code", side_effect=Stopped("far enough")),
                self.assertRaises(Stopped),
            ):
                install.install()
            self.assertEqual(made, wanted)
        self.assertEqual([path.name for path in folder.glob("*.new*")], [])

    def test_the_jobs_get_the_new_key_of_the_archive_and_nothing_else_changes(self):
        folder = self.state / "oxidized"
        folder.mkdir()
        (folder / "git-key").write_text("new", encoding="utf-8")
        (folder / "known-hosts").write_text("gitea x", encoding="utf-8")
        services.settings.set(BACKUP_REMOTE="ssh://gitea/archive", AGE_RECIPIENTS="mine")
        ours = {"remote": "ssh://gitea/archive", "git_key": "old", "recipients": "two of them"}
        kept = {
            name: {"x": "1"} for name in [*install.NETBOX_LOGINS, "netdisco/read", "netdisco/queue"]
        }
        for remote, key in (("ssh://gitea/archive", "new"), ("ssh://elsewhere/archive", "old")):
            store = Mock()
            store.bao.return_value = "id"
            entries = kept | {
                name: ours | {"remote": remote} for name in ("archive/write", "archive/read")
            }
            store.get.side_effect = entries.get
            store.put.side_effect = lambda path, entries=entries, **values: entries.update(
                {path: values}
            )
            with (
                patch.multiple(install, OXIDIZED=folder, TFVARS=self.state / "vars.json"),
                patch.object(install, "Vault", return_value=store),
                patch.object(install, "script"),
            ):
                install.vault()
            for name in ("archive/write", "archive/read"):
                self.assertEqual(entries[name], ours | {"remote": remote, "git_key": key})


class CutOff(Case):
    @unittest.skipUnless(sys.platform == "linux", "runs a part of the shell script")
    def test_a_start_that_was_cut_off_does_not_stop_the_next_one(self):
        """Compose leaves the next container of a service under a name of its own, and then trips over it."""
        script = (ROOT / "automation/foundation.sh").read_text(encoding="utf-8")
        step = script.split("# A start that was cut off", 1)[1].split("# --build", 1)[0]
        tool = self.state / "docker"
        names = "ab12cd34ef56_p-1-netbox-1 p-1-runner-1 other_p-12-x"
        tool.write_text(
            f'#!/bin/sh\necho "$*" >> {self.state}/calls\n[ "$1" != ps ] || printf "%s\\n" {names}\n',
            encoding="utf-8",
        )
        tool.chmod(0o755)
        env = {"PATH": f"{self.state}:{os.environ['PATH']}"}
        subprocess.run(["sh", "-euc", "project=p-1\n#" + step], env=env, check=True)
        looked, *removed = (self.state / "calls").read_text().splitlines()
        self.assertIn("--filter status=created", looked)
        self.assertEqual(removed, ["rm ab12cd34ef56_p-1-netbox-1"])


class Rights(unittest.TestCase):
    def test_only_people_make_api_tokens_of_their_own(self):
        """NetBox lets every account do it: a copied token of a job could then outlive its replacement."""
        config = (ROOT / "deploy/compose/netbox/plugins.py").read_text(encoding="utf-8")
        rights = next(
            eval(compile(ast.Expression(node.value), "plugins.py", "eval"))
            for node in ast.parse(config).body
            if isinstance(node, ast.Assign) and node.targets[0].id == "DEFAULT_PERMISSIONS"
        )
        self.assertEqual({name.split(".")[0] for name in rights}, {"extras"})
        self.assertEqual(rights["extras.view_notification"], ({"user": "$user"},))
        rights = yaml.safe_load((ROOT / "gitops/netbox/access.yml").read_text(encoding="utf-8"))
        for name, group in rights["groups"].items():
            with self.subTest(name):
                (tokens,) = (p for p in group["permissions"] if "users.token" in p["object_types"])
                self.assertEqual(tokens["constraints"], {"user": "$user"})

    def test_what_somebody_changed_in_the_rights_of_the_jobs_is_shown_first(self):
        kinds = [{"app_label": "dcim", "model": f"kind{n}"} for n in range(12)]
        live, made = {}, []

        def call(method, path, body=None):
            if method == "GET":
                if path.startswith("core/"):
                    return {"results": kinds}
                name = path.split("?name=")[-1].replace("%20", " ")
                return {"results": [live[name]] if name in live else []}
            made.append((method, body))
            if "actions" in body:
                live[body["name"]] = body | {"id": 1, "enabled": True}
            return {"id": 1}

        used = []
        for name, value in {
            "inside": Mock(),
            "_branches": Mock(),
            "password": lambda name: "x",
            "_netbox_works": lambda: True,
            "netbox": lambda: SimpleNamespace(call=call),
            "in_use": lambda: bool(used),
        }.items():
            self.enterContext(patch.object(install, name, value))
        install.inventory()
        used.append(1)
        made.clear()
        asked = self.enterContext(patch.object(install, "agreed", side_effect=Stopped("asked")))
        was = json.loads(json.dumps(live))
        install.inventory()
        asked.assert_not_called()
        self.assertEqual(live, was)
        read = live["NetOps jobs: read"]
        read["object_types"] = [*read["object_types"][1:], "users.token"]
        made.clear()
        with self.assertRaisesRegex(Stopped, "asked"):
            install.inventory()
        self.assertNotIn("PATCH", [method for method, _ in made])
        ((_, (line,)), _) = asked.call_args
        self.assertEqual(line, "NetOps jobs: read: object_types -users.token +dcim.kind0")

    def test_nobody_but_the_sync_may_see_the_login_of_a_data_source(self):
        """NetBox's API shows it to everybody who may view one."""
        doc = yaml.safe_load((ROOT / "gitops/netbox/access.yml").read_text(encoding="utf-8"))
        for name, group in doc["groups"].items():
            for permission in group["permissions"]:
                self.assertNotIn("core.datasource", permission["object_types"], name)
        kinds = [{"app_label": "core", "model": m} for m in ("datasource", "datafile")]
        made = []

        def call(method, path, body=None):
            if method != "GET":
                made.append((path, body))
                return {"id": 1}
            return {"results": kinds if path.startswith("core/") else []}

        with (
            patch.object(install, "inside"),
            patch.object(install, "password", return_value="x"),
            patch.object(install, "_netbox_works", return_value=True),
            patch.object(install, "netbox", lambda: SimpleNamespace(call=call)),
        ):
            install.inventory()
        granted = {
            kind for path, body in made if "permissions" in path for kind in body["object_types"]
        }
        self.assertIn("core.datafile", granted)
        self.assertNotIn("core.datasource", granted)

    def test_a_login_of_the_jobs_counts_only_from_their_network(self):
        script = (ROOT / "automation/openbao.sh").read_text(encoding="utf-8")
        role = script.split('authed write "auth/approle/role/', 1)[1].split("done", 1)[0]
        for bound in ("secret_id_bound_cidrs", "token_bound_cidrs"):
            self.assertIn(bound + '="$bound"', role)
        starts = (ROOT / "automation/foundation.sh").read_text(encoding="utf-8")
        self.assertIn('= "$(cat "$state/jobs-network")" ] || sh automation/openbao.sh policies', starts)

    def test_netdiscos_administrator_may_not_switch_ports(self):
        script = (ROOT / "automation/foundation.sh").read_text(encoding="utf-8")
        self.assertNotIn('port_control => "true"', script)

    def test_an_installed_one_loses_that_right_once(self):
        done, kept = [], {}
        with (
            patch.object(install, "stored", return_value="x"),
            patch.object(install, "script", lambda *args: done.append(args)),
            patch.object(
                install,
                "settings",
                SimpleNamespace(get=lambda key: kept.get(key, ""), set=lambda **new: kept.update(new)),
            ),
        ):
            install.poller()
            install.poller()
        self.assertEqual(done, [("foundation.sh", "admin", "netdisco-ports-off")])


class GitHubLogin(unittest.TestCase):
    def test_a_netrc_entry_does_not_replace_the_token(self):
        with tempfile.TemporaryDirectory() as home:
            netrc = Path(home, "netrc")
            netrc.write_text("machine git.example.org login me password mine\n", encoding="utf-8")
            netrc.chmod(0o600)
            said = {"NETRC": str(netrc), "https_proxy": "http://proxy.example.org:3128", "no_proxy": ""}
            with patch.dict(os.environ, said):
                session = yours.GitHub("https://git.example.org/acme/settings", "token").http.session
                seen = []
                session.send = lambda request, **more: (
                    seen.append((request, more))
                    or Mock(status_code=200, content=b"", is_redirect=False)
                )
                session.request("GET", "https://git.example.org/api/v3/x")
        ((request, more),) = seen
        self.assertEqual(request.headers["Authorization"], "Bearer token")
        self.assertEqual(more["proxies"]["https"], "http://proxy.example.org:3128")


class Certificate(Case):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(address, "TLS", self.state))
        (self.state / "server.crt").write_text("chain", encoding="utf-8")
        services.settings.set(PUBLIC_NAME="old.example.com", PUBLIC_TLS="/tls/a /tls/b")
        self.enterContext(patch.object(address, "terminal", lambda: False))
        self.enterContext(patch.object(install, "_start"))
        self.enterContext(patch.object(install, "netbox_objects"))
        self.enterContext(
            patch.object(
                address,
                "_openssl",
                lambda *args, text=None: (
                    "does match" if args[-1] == "old.example.com" else "does NOT match"
                ),
            )
        )

    def test_the_advice_is_the_whole_command(self):
        with patch.object(address, "days_left", return_value=5):
            self.assertTrue(
                address.expiring().endswith("sh setup.sh address old.example.com CERTIFICATE KEY")
            )

    def test_a_name_alone_keeps_the_certificate_that_fits_it(self):
        address.set_address("old.example.com")
        self.assertEqual(services.settings.get("PUBLIC_TLS"), "/tls/server.crt /tls/server.key")

    def test_one_that_does_not_fit_goes_only_when_somebody_says_so(self):
        with self.assertRaisesRegex(Stopped, "not for new.example.com"):
            address.set_address("new.example.com")
        self.assertEqual(services.settings.get("PUBLIC_TLS"), "/tls/a /tls/b")
        with (
            patch.object(address, "terminal", lambda: True),
            patch("builtins.input", return_value="y"),
        ):
            address.set_address("new.example.com")
        self.assertEqual(services.settings.get("PUBLIC_TLS"), "")


class Health(Case):
    NOW = datetime(2026, 1, 31, 12, tzinfo=UTC)

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(yours, "SEEN", self.state / "seen.json"))

    def seen(self, **values):
        yours.SEEN.write_text(json.dumps(values), encoding="utf-8")

    def test_a_sync_that_stopped_and_a_proposal_that_waits_are_named(self):
        def ago(**time):
            return (self.NOW - timedelta(**time)).isoformat()

        notes = {}
        self.assertEqual(upkeep.following(notes, self.NOW), "", "just installed")
        self.assertIn("not followed", upkeep.following(notes, self.NOW + timedelta(minutes=61)))
        self.seen(done=ago(minutes=2), waiting=ago(hours=23))
        self.assertEqual(upkeep.following(notes, self.NOW), "")
        self.seen(done=ago(minutes=2), waiting=ago(hours=25))
        self.assertIn("second approval", upkeep.following(notes, self.NOW))
        self.seen(done=ago(hours=2), waiting=False)
        self.assertIn("not followed", upkeep.following(notes, self.NOW))

    def test_a_failed_sync_is_not_noted_as_one_that_got_through(self):
        with patch.object(yours, "sync", side_effect=Stopped("no")), self.assertRaises(Stopped):
            yours._watched(print)
        self.assertFalse(yours.SEEN.exists())

    def test_settings_that_still_wait_are_said_and_nobody_believes_a_person_is_out(self):
        self.enterContext(patch.object(install, "_no_changes"))
        self.enterContext(patch.object(install, "_git_admin"))
        self.enterContext(patch.object(install, "follow"))
        self.enterContext(patch.object(install, "_people", return_value=""))
        self.enterContext(patch.object(install, "reviewed", return_value=""))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # a release has no such list
        (root / "automation").mkdir()
        (root / "automation/access.yml").write_text("people: {}", encoding="utf-8")
        self.enterContext(patch.object(install, "ROOT", root))
        with patch.object(yours, "pending", return_value=True):
            install.merged()
            self.assertIn("second approval", self.said.getvalue())
            with self.assertRaisesRegex(Waiting, "still has access"):
                install.access()
        with patch.object(yours, "pending", return_value=False):
            install.access()

    def test_the_nightly_look_applies_nothing_and_names_nobody(self):
        ran = []

        def script(name, *args):
            ran.append(args)
            if name == "netbox-access.sh":
                return "PATCH users/users/5/ {}\nPlan sha256: 1\n"
            if name == "gitea-objects.sh":
                raise Stopped("Gitea: jdoe")
            return "Nothing\n"

        with (
            patch.object(upkeep, "script", script),
            patch.object(install, "netbox_plan", return_value={"adds": 0, "changes": ["x"]}),
            patch.object(install, "_installed", return_value=False) as installed,
        ):
            self.assertEqual((upkeep.drift(), ran), ("", []), "a version that waits is no difference")
            installed.return_value = True
            said = upkeep.drift()
        self.assertEqual(set(ran), {("plan",)})
        self.assertIn("Gitea could not be compared", said)
        self.assertIn(
            "not as in Git: Who may do what in NetBox, Fields, links and tags in NetBox", said
        )
        self.assertNotIn("jdoe", said)
        self.assertNotIn("users/5", said)

    def test_only_what_changes_something_is_asked_about(self):
        rows = [
            {"name": "new", "before": {"state": "absent"}, "after": {"state": "present"}},
            {"name": "old", "before": {"label": "a"}, "after": {"label": "b"}},
        ]
        said = f"approval={'0' * 64} differences={base64.b64encode(json.dumps(rows).encode()).decode()}"
        with patch.object(install, "_netbox_play", return_value=said):
            plan = install.netbox_plan()
        self.assertEqual((plan["adds"], plan["changes"]), (1, ['old: label "a" -> "b"']))

    def test_a_new_name_of_the_server_is_no_change_somebody_made(self):
        def changes(moved, was, now="https://netops.example.com:8002/a/{{ object.name }}.cfg", **more):
            rows = [
                {
                    "name": "link x",
                    "before": {"link_url": was} | more,
                    "after": {"link_url": now} | dict.fromkeys(more, 1),
                }
            ]
            said = f"approval={'0' * 64} differences={base64.b64encode(json.dumps(rows).encode()).decode()}"
            with patch.object(install, "_netbox_play", return_value=said):
                return install.netbox_plan(moved)["changes"]

        old = "https://10.1.2.3:8002/a/{{ object.name }}.cfg"
        self.assertEqual(changes(True, old), [])
        self.assertEqual(len(changes(False, old)), 1)
        # Somebody's own link, port or button text is still shown first.
        self.assertEqual(len(changes(True, "https://10.1.2.3:8002/mine")), 1)
        self.assertEqual(len(changes(True, "https://10.1.2.3:9000/a/{{ object.name }}.cfg")), 1)
        self.assertEqual(changes(True, old, weight=2), ["link x: weight 2 -> 1"])

    def test_a_missed_merge_of_the_standard_is_fetched_once(self):
        code = self.state / "code"

        def git(*args):
            who = ("-c", "user.name=x", "-c", "user.email=x@x", "-c", "core.autocrlf=false")
            return subprocess.run(
                ["git", "-C", str(code), *who, *map(str, args)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout

        (code / "standards").mkdir(parents=True)
        (code / "standards/a.yml").write_bytes(b"new\r\n")
        (code / "other").write_text("x", encoding="utf-8")
        git("init", "-q", "-b", "main")
        git("add", "-A")
        git("commit", "-qm", "1")
        self.enterContext(patch.object(upkeep, "STATE", self.state))
        self.enterContext(patch.object(services, "GITEA_REPO", str(code)))
        self.enterContext(patch.object(services, "git", git))
        source, files, synced = {"id": 3, "enabled": True}, [], []

        def call(method, path, body=None):
            if method == "POST":
                synced.append(path)
                return None
            return {"results": [source] if "data-sources" in path else files}

        self.enterContext(patch.object(services, "netbox", lambda: SimpleNamespace(call=call)))
        files[:] = [{"path": "standards/a.yml", "hash": "old"}, {"path": "uv.lock", "hash": "1"}]
        notes = {}
        self.assertEqual(upkeep.standard(notes), "")
        self.assertEqual(synced, ["core/data-sources/3/sync/"])
        self.assertIn("does not have the merged standard", upkeep.standard(notes))
        self.assertEqual(len(synced), 1, "one for each merge")
        import hashlib

        files[0]["hash"] = hashlib.sha256(b"new\r\n").hexdigest()
        self.assertEqual(upkeep.standard(notes), "")
        self.assertEqual(notes["standard"], {})
        files[0]["hash"], source["enabled"] = "old", False
        self.assertEqual(upkeep.standard(notes), "")
        self.assertEqual(len(synced), 1, "switched off by a person")

    def test_configurations_netbox_missed_are_fetched_once(self):
        source = {"id": 4, "enabled": True, "last_synced": "2026-07-01T10:00:00Z"}
        commit, synced = {"id": "a", "timestamp": "2026-07-01T11:00:00+02:00"}, []

        def call(method, path, body=None):
            return synced.append(path) if method == "POST" else {"results": [source]}

        git = SimpleNamespace(call=lambda *args, **more: {"commit": commit})
        self.enterContext(patch.object(services, "netbox", lambda: SimpleNamespace(call=call)))
        self.enterContext(patch.object(services, "gitea", lambda: git))
        notes = {}
        self.assertEqual(upkeep.configurations_seen(notes), "")
        self.assertEqual(synced, [], "NetBox has them: 11:00 there is 9:00 here")
        commit.update(id="b", timestamp="2026-07-01T10:30:00Z")
        self.assertEqual(upkeep.configurations_seen(notes), "")
        self.assertEqual(synced, ["core/data-sources/4/sync/"])
        self.assertIn("newest configurations", upkeep.configurations_seen(notes))
        self.assertEqual(len(synced), 1)
        source["last_synced"] = "2026-07-01T10:31:00Z"
        self.assertEqual(upkeep.configurations_seen(notes), "")
        self.assertEqual(notes["observed"], {})
        commit.update(id="c", timestamp=datetime.now(UTC).isoformat())
        self.assertEqual(upkeep.configurations_seen(notes), "")
        self.assertEqual(len(synced), 1, "its notice may be on its way")


if __name__ == "__main__":
    unittest.main()
