import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from connectors.solarwinds import connector
from lab.swis import simulator
from netops_inventory import onboard, source
from tools.setup import push_login, services, steps, upkeep

STEP = {step.id: step for step in steps.STEPS}


class Store(dict):
    """OpenBao without OpenBao."""

    def put(self, path, **fields):
        self[path] = fields

    def get(self, path):
        return dict(super().get(path, {}))


class Setup(unittest.TestCase):
    """The onboarding steps against a SolarWinds with its usual self-signed certificate."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store()
        for target, value in {
            (steps, "ROOT"): self.root,
            (steps, "PROGRESS"): self.root / "onboarding.json",
            (steps, "Vault"): lambda: self.store,
            (steps, "_docker_networks"): lambda wanted: None,
            (services, "FOUNDATION"): self.root,
        }.items():
            patcher = patch.object(*target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        context = simulator()
        self.orion, env = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.login = {
            "server": env["SWIS_URL"],
            "kind": "password",
            "username": "lab",
            "password": env["SWIS_PASSWORD"],
        }
        self.session = steps.Session()

    def take(self, step_id, /, **answers):
        step = STEP[step_id]
        fields = step.fields(self.session)
        answers = {f.name: f.default for f in fields} | answers
        result = step.run(self.session, answers)
        if result.ok:
            self.session.finish(step, answers, fields)
        return result

    def connect(self):
        self.assertTrue(self.take("networks", networks="192.0.2.0/24").ok)
        self.take("solarwinds", **self.login)
        self.assertTrue(self.take("solarwinds", **self.login, trust=True).ok)

    def test_networks_must_be_specific(self):
        for text, answer in (
            ("", "at least one"),
            ("192.0.2.7/24", "did you mean 192.0.2.0/24"),
            ("0.0.0.0/0", "far too large"),
            ("switches", "not a network"),
        ):
            result = self.take("networks", networks=text)
            self.assertFalse(result.ok)
            self.assertIn(answer, result.message)
        self.assertFalse((self.root / steps.ONBOARDING).exists())

    def test_self_signed_certificate_needs_a_person_once(self):
        first = self.take("solarwinds", **self.login)
        self.assertFalse(first.ok)
        self.assertIn("cannot verify", first.message)
        self.assertEqual(self.store, {})
        self.assertIn("trust", [f.name for f in STEP["solarwinds"].fields(self.session)])
        # Not ticking the box is not trusting it.
        self.assertFalse(self.take("solarwinds", **self.login, trust=False).ok)
        self.assertTrue(self.take("solarwinds", **self.login, trust=True).ok)
        kept = self.store["solarwinds/read"]
        self.assertEqual(kept["fingerprint"], self.session.memory["certificate SolarWinds"]["sha256"])
        # Another certificate at the same address is refused, before the login is sent.
        env = {
            "SWIS_URL": kept["url"],
            "SWIS_USER": "lab",
            "SWIS_PASSWORD": "x",
            "SWIS_FINGERPRINT": "AB" * 32,
        }
        with patch.dict(os.environ, env), self.assertRaises(source.requests.exceptions.SSLError):
            connector.Client().query("SELECT NodeID FROM Orion.Nodes")

    def test_wrong_logins_say_what_to_do_and_store_nothing(self):
        self.take("solarwinds", **self.login)
        wrong = self.take("solarwinds", **self.login | {"password": "canary"}, trust=True)
        self.assertIn("refused the username or password", wrong.message)
        self.assertNotIn("canary", wrong.message)
        self.assertIn(
            "Enter the API key", self.take("solarwinds", **self.login | {"kind": "key"}).message
        )
        nowhere = self.take("solarwinds", **self.login | {"server": "127.0.0.1:1"})
        self.assertIn("Cannot connect", nowhere.message)
        self.assertEqual(self.store, {})

    def test_progress_is_kept_without_secrets(self):
        self.connect()
        text = (self.root / "onboarding.json").read_text()
        self.assertNotIn(self.login["password"], text)
        self.assertEqual(steps.Session().done, ["networks", "solarwinds"])
        # A new session asks SolarWinds again with the stored login.
        self.assertTrue(STEP["mapping"].reference(steps.Session())[1])

    def test_clearpass_is_listened_to_never_asked(self):
        from lab.clearpass import message

        stored = {"COMPOSE_PROFILES": "netbox,health"}
        kept = type(
            "Kept", (), {"get": lambda s, k: stored.get(k, ""), "set": lambda s, **v: stored.update(v)}
        )()
        started, arrived = [], []
        for name, value in {
            "settings": kept,
            "compose": lambda *args: started.append(args),
            "inside": lambda *args, **options: "\n".join(arrived),
        }.items():
            patcher = patch.object(steps, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for wrong in ("", "clearpass.example.net", "192.0.2.0/24", "0.0.0.0", '192.0.2.1"', "::1"):
            self.assertFalse(self.take("clearpass", senders=wrong).ok, wrong)
        self.assertEqual((started, stored), ([], {"COMPOSE_PROFILES": "netbox,health"}))
        with patch.object(steps.ClearPass, "wait", 0):
            silent = self.take("clearpass", senders="192.0.2.100, 192.0.2.101")
            self.assertTrue(silent.ok)
            self.assertIn("Nothing has arrived yet", silent.message)
            self.assertEqual(
                stored["SYSLOG_FROM"], """'netmask("192.0.2.100/32") or netmask("192.0.2.101/32")'"""
            )
            self.assertEqual(stored["COMPOSE_PROFILES"], "netbox,health,syslog")
            arrived.append(
                "<143>Dec 23 ClearPass Endpoint.MAC-Address=00408c000001,Endpoint.Status=Known"
            )
            self.assertIn(
                "not endpoint messages in CEF", self.take("clearpass", senders="192.0.2.100").message
            )
            arrived.append(message("00408c000001", "Network Camera", "Axis Network Camera"))
            self.assertEqual(self.take("clearpass", senders="192.0.2.100").rows, [("Camera", 1)])
        self.assertEqual(stored["COMPOSE_PROFILES"], "netbox,health,syslog")
        self.assertEqual(self.store, {})

    def test_cloudvision_is_chosen_only_when_it_has_the_switches(self):
        from lab.cloudvision import TOKEN, Tenant
        from lab.cloudvision import simulator as cloud

        self.assertTrue(self.take("networks", networks="192.0.2.0/24").ok)
        restarted, tenant = [], Tenant()
        here = [
            {"name": name, "platform": platform, "site": "Harbor"}
            for name, platform in (("leaf-02", "eos"), ("access-01", "ios"))
        ]
        for name, value in {
            "OXIDIZED": self.root / "oxidized",
            "chosen": lambda session: here,
            "compose": lambda *args: restarted.append(args),
        }.items():
            patcher = patch.object(steps, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        with cloud(tenant) as (url, _):
            login = {"server": url, "token": TOKEN}
            self.assertIn("cannot verify", self.take("cloudvision", **login).message)
            wrong = self.take("cloudvision", server=url, token="canary", trust=True)
            self.assertIn("refused the token", wrong.message)
            silent = self.take("cloudvision", **login, trust=True)
            self.assertIn("none of the chosen", silent.message)
            self.assertEqual((self.store, restarted), ({}, []))
            self.assertIsNone(steps.documents(steps.ONBOARDING).get("read_from_cloudvision"))
            here.append({"name": "leaf-01", "platform": "eos", "site": "Harbor"})
            result = self.take("cloudvision", **login, trust=True, switches="LEAF-01, Depot East")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(
            [row[:2] for row in result.rows], [("leaf-02", "by SSH"), ("leaf-01", "by CloudVision")]
        )
        self.assertEqual(
            steps.documents(steps.ONBOARDING)["read_from_cloudvision"], ["LEAF-01", "Depot East"]
        )
        self.assertEqual(set(self.store["cloudvision/read"]), {"url", "token", "fingerprint"})
        self.assertIn(TOKEN, (self.root / "oxidized/cloudvision").read_text())
        self.assertNotIn(TOKEN, (self.root / "onboarding.json").read_text())
        self.assertEqual(restarted, [("restart", "oxidized", "oxidized-trigger")])

    def test_an_administrator_password_is_typed_twice_and_not_kept(self):
        made = {}
        self.store.add_administrator = made.__setitem__
        answers = {"name": "jdoe", "password": "canary-canary-1", "again": "canary-canary-1"}
        self.assertFalse(self.take("account", **answers | {"again": "canary"}).ok)
        self.assertEqual(made, {})
        self.assertTrue(self.take("account", **answers).ok)
        self.assertEqual(made, {"jdoe": "canary-canary-1"})
        kept = (self.root / "onboarding.json").read_text()
        self.assertIn("jdoe", kept)
        self.assertNotIn("canary", kept)

    def test_mapping_is_previewed_and_written_as_differences(self):
        self.orion.nodes[0]["custom"] = {"Plant": "HARBOR", "Community": "public"}
        self.orion.nodes[1]["custom"] = {"Plant": "Harbor"}
        self.connect()
        _, rows = STEP["mapping"].reference(self.session)
        names = [row[0] for row in rows]
        self.assertIn("custom.Plant", names)
        self.assertNotIn("custom.Community", names)
        wrong = self.take("mapping", site="custom.Plants")
        self.assertIn("Did you mean custom.Plant?", wrong.message)
        self.assertFalse((self.root / steps.MAPPING).exists())
        result = self.take("mapping", site="custom.Plant", models="PA-440 = panos firewall")
        self.assertTrue(result.ok)
        table = {row[0]: row for row in result.rows}
        self.assertIn("harbor", table["access-01"][6])
        self.assertEqual(table["fw-01"][4:6], ("panos", "firewall"))
        kept = steps.documents(steps.MAPPING)["fields"]
        self.assertEqual(set(kept), {"site", "platform", "role"})
        # The form shows what is stored, and emptying it goes back to the built-in rules.
        shown = {f.name: f.default for f in STEP["mapping"].fields(self.session)}
        self.assertEqual((shown["site"], shown["models"]), ("custom.Plant", "PA-440 = panos firewall"))
        self.assertTrue(self.take("mapping", site="", models="").ok)
        self.assertEqual(steps.documents(steps.MAPPING)["fields"], {})

    def test_what_ssh_says_is_not_mixed_up_with_what_the_switch_prints(self):
        config = "hostname sw1\ninterface Vlan10\n no ip unreachables\n"
        good = {"show version": "Cisco IOS\n", "show running-config": config}
        banner = "Unauthorized access is refused. Permission denied to strangers. Do not resolve.\n"
        self.assertEqual(steps.read_ssh(good, banner), ("", "sw1"))
        for said, answer in (
            ("netops@192.0.2.1: Permission denied (password).\n", "refused the login"),
            ("ssh: connect to host 192.0.2.1 port 22: Connection timed out\n", "no SSH connection"),
            (
                "Unable to negotiate with 192.0.2.1 port 22: no matching key exchange method found. "
                "Their offer: diffie-hellman-group1-sha1\n",
                "diffie-hellman-group1-sha1",
            ),
            (banner, "may not read the configuration"),
        ):
            self.assertIn(answer, steps.read_ssh(dict.fromkeys(good, ""), said)[0])
        limited = good | {"show inventory": "% Authorization failed.\n"}
        self.assertEqual(steps.read_ssh(limited, "")[0], "signed in, but may not run: show inventory")

    def test_a_login_for_pushes_is_judged_by_what_the_switch_says(self):
        for answers, said, reason in (
            ({"show privilege": "Current privilege level is 15\n"}, "", ""),
            ({"show privilege": "Current privilege level is 1\n"}, "", "privilege 1"),
            (
                {"show privilege": ""},
                "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @",
                "another host key",
            ),
            ({"show privilege": ""}, "x@192.0.2.1: Permission denied (password).", "refused the login"),
        ):
            with patch.object(push_login, "ssh_answers", return_value=(answers, said)):
                found = push_login.problem("192.0.2.1", "u", "p", "")
                self.assertTrue(found == "" if not reason else reason in found, found)

    @unittest.skipUnless(os.name == "posix", "runs the shell script")
    def test_the_login_test_runs_every_command_with_the_old_methods_allowed(self):
        """The script itself, with an `ssh` that prints its arguments."""
        with tempfile.TemporaryDirectory() as bin_:
            ssh = Path(bin_, "ssh")
            ssh.write_text('#!/bin/sh\necho "$@"\necho "said by ssh" >&2\n')
            ssh.chmod(0o755)
            done = subprocess.run(
                ["sh", "-c", steps.SSH],
                env={
                    "PATH": f"{bin_}:{os.environ['PATH']}",
                    "ADDRESS": "192.0.2.1",
                    "LOGIN_USER": "netops",
                    "LOGIN_PASSWORD": "x",
                    "COMMANDS": "show version\nshow running-config",
                },
                capture_output=True,
                text=True,
                check=True,
            )
        rows = done.stdout.splitlines()
        self.assertEqual(
            [row for row in rows if row.startswith("== ")],
            ["== show version", "== show running-config", "== ssh said"],
        )
        for command in ("show version", "show running-config"):
            row = next(row for row in rows if row.endswith(f"-l netops 192.0.2.1 {command}"))
            self.assertIn("diffie-hellman-group14-sha1", row)
            self.assertIn("aes128-cbc", row)

    def test_only_the_chosen_devices_are_imported(self):
        self.connect()
        self.take("mapping")
        self.assertFalse(self.take("devices", names=["fw-01"]).ok)
        self.assertTrue(self.take("devices", names=["access-01", "core-01"]).ok)
        self.assertEqual({d["name"] for d in steps.chosen(self.session)}, {"access-01", "core-01"})
        held = steps.preview(self.session, onboard.start_with(self.root / steps.ONBOARDING))["devices"]
        self.assertIn("not in start_with", next(d for d in held if d["name"] == "edge-01")["blocking"])
        self.assertTrue(self.take("devices", names=[]).ok)
        self.assertNotIn("start_with", steps.documents(steps.ONBOARDING))
        self.assertGreater(len(steps.chosen(self.session)), 2)

    def test_changing_an_answer_reopens_what_was_checked_against_it(self):
        self.connect()
        self.take("mapping")
        self.take("devices", names=["access-01"])
        self.assertEqual(self.session.done, ["networks", "solarwinds", "mapping", "devices"])
        self.take("networks", networks="192.0.2.0/25")
        self.assertEqual(self.session.done, ["networks", "solarwinds", "mapping"])

    def test_tables_show_text_as_it_is(self):
        """:CD: in a fingerprint is no emoji and [b] in a name no markup."""
        from textual.app import App

        from tools.setup.screens import Onboarding

        class Page(App):
            def compose(self):
                yield Onboarding.table(("SHA-256",), [("65:CD:37",), ("sw[b]1",)])

        async def shown():
            page = Page()
            async with page.run_test(size=(40, 10)) as pilot:
                await pilot.pause()
                return page.export_screenshot()

        picture = asyncio.run(shown())
        self.assertIn("65:CD:37", picture)
        self.assertIn("sw[b]1", picture)

    def test_an_empty_box_looks_empty(self):
        from textual.app import App
        from textual.widgets import Checkbox, SelectionList

        from tools.setup.screens import Onboarding

        class Page(App):
            CSS = Onboarding.CSS

            def compose(self):
                yield Checkbox("no", False, compact=True)
                yield Checkbox("yes", True, compact=True)
                yield SelectionList(("a", 1, False), ("b", 2, False), ("c", 3, True), ("d", 4, True))

        async def crosses():
            page = Page()
            async with page.run_test(size=(40, 12)) as pilot:
                await pilot.pause()
                found = []
                for box in [*page.query(Checkbox), page.query_one(SelectionList)]:
                    # The X of every line, and whether its colour differs from what is behind it.
                    for y in range(box.size.height):
                        for piece in box.render_line(y):
                            if piece.text == "X":
                                found.append(piece.style.color != piece.style.bgcolor)
                    if isinstance(box, SelectionList):
                        box.highlighted = 3
                        await pilot.pause()
                        found += [
                            p.style.color != p.style.bgcolor
                            for p in box.render_line(3)
                            if p.text == "X"
                        ]
                return found

        self.assertEqual(asyncio.run(crosses()), [False, True, False, False, True, True, True])

    def test_screens(self):
        """A person at the terminal: a typo, an untrusted certificate, then on to the mapping."""
        from textual.widgets import Button, Checkbox, Input, Static

        from tools.setup.screens import Onboarding

        async def drive():
            app = Onboarding()

            async def settled():
                for _ in range(200):
                    await pilot.pause(0.05)
                    if (
                        not app.busy
                        and app.query("#status").results(Static)
                        and len(app.query("#buttons"))
                    ):
                        if not app.query("LoadingIndicator"):
                            return
                self.fail("the screen never settled")

            async with app.run_test(size=(140, 60)) as pilot:
                await settled()
                app.query_one("#field-networks", Input).value = "192.0.2.7/24"
                await pilot.press("ctrl+s")
                await settled()
                self.assertTrue(app.query_one("#next", Button).disabled)
                app.query_one("#field-networks", Input).value = "192.0.2.0/24"
                await pilot.press("ctrl+s")
                await settled()
                await pilot.press("ctrl+n")
                await settled()
                self.assertEqual(app.step.id, "solarwinds")
                self.assertFalse(app.query_one("#field-key").parent.parent.display)
                for name in ("server", "username", "password"):
                    app.query_one(f"#field-{name}", Input).value = self.login[name]
                await pilot.press("ctrl+s")
                await settled()
                # What was typed survives, so only the box is left to tick.
                self.assertEqual(app.query_one("#field-password", Input).value, self.login["password"])
                app.query_one("#field-trust", Checkbox).value = True
                await pilot.press("ctrl+s")
                await settled()
                self.assertIn("solarwinds", app.session.done)
                await pilot.press("ctrl+n")
                await settled()
                self.assertEqual(app.step.id, "mapping")
                await pilot.press("ctrl+s")
                await settled()
                self.assertIn("mapping", app.session.done)
                # The result is on the screen, not somewhere below it; scrolling there takes a moment.
                for _ in range(40):
                    last = app.query("DataTable").last()
                    if app.screen.region.contains_region(last.region):
                        break
                    await pilot.pause(0.05)
                else:
                    self.fail(f"the result is not on the screen: {last.region}")
                if folder := os.getenv("SCREENSHOTS"):
                    Path(folder, "mapping.svg").write_text(app.export_screenshot(), encoding="utf-8")

        asyncio.run(drive())


class Files(unittest.TestCase):
    def test_settings_change_only_what_is_named(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "compose.env")
            path.write_text("A=1\nPASS=x=y\n", encoding="utf-8")
            with patch.object(services.Settings, "path", path):
                self.assertFalse(services.settings.set(A="1"))
                self.assertTrue(services.settings.set(A="2", NEW='{"a": 1}'))
                self.assertEqual(services.settings.get("PASS"), "x=y")
            self.assertEqual(path.read_text(encoding="utf-8"), 'A=2\nPASS=x=y\nNEW={"a": 1}\n')
            if sys.platform != "win32":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_the_folder_gets_what_was_merged_and_keeps_local_edits(self):
        def git(folder, *args):
            who = ("-c", "user.name=x", "-c", "user.email=x@x", "-c", "core.autocrlf=false")
            subprocess.run(["git", "-C", str(folder), *who, *args], check=True, capture_output=True)

        with tempfile.TemporaryDirectory() as folder:
            gitea, here = Path(folder, "gitea"), Path(folder, "here")
            gitea.mkdir()
            git(gitea, "init", "-q", "-b", "main")
            for name in ("access.yml", "old.yml", "kept.yml"):
                (gitea / name).write_text("1\n", newline="\n")
            git(gitea, "add", "-A")
            git(gitea, "commit", "-q", "-m", "1")
            git(folder, "clone", "-q", str(gitea), str(here))
            git(here, "config", "core.autocrlf", "false")
            # In the browser: one file changed, one removed, one added.
            (gitea / "access.yml").write_text("2\n", newline="\n")
            (gitea / "old.yml").unlink()
            (gitea / "new name.yml").write_text("2\n", newline="\n")
            git(gitea, "add", "-A")
            git(gitea, "commit", "-q", "-m", "2")
            (here / "kept.yml").write_text("mine\n", newline="\n")
            with (
                patch.object(services, "ROOT", here),
                patch.object(services, "GITEA_REPO", str(gitea)),
                patch.object(services, "LOG", Path(folder, "log")),
                patch.object(services, "stored", lambda name: "x"),
            ):
                services.follow()
                self.assertEqual((here / "access.yml").read_text(), "2\n")
                self.assertEqual((here / "new name.yml").read_text(), "2\n")
                self.assertFalse((here / "old.yml").exists())
                self.assertEqual((here / "kept.yml").read_text(), "mine\n")
                self.assertEqual(services.git("status", "--porcelain").split(), ["M", "kept.yml"])
                (gitea / "kept.yml").write_text("theirs\n", newline="\n")
                git(gitea, "commit", "-qam", "3")
                head = services.git("rev-parse", "HEAD")
                with self.assertRaisesRegex(services.Stopped, "Edited here and also changed.*kept.yml"):
                    services.follow()
                self.assertEqual((here / "kept.yml").read_text(), "mine\n")
                self.assertEqual(services.git("rev-parse", "HEAD"), head)
                (here / "kept.yml").write_text("theirs\n", newline="\n")  # what publish() leaves behind
                services.follow()
                self.assertEqual(services.git("status", "--porcelain"), "")

    def test_a_failed_command_never_shows_its_secrets(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(services, "LOG", Path(folder, "log")),
        ):
            with self.assertRaises(services.Stopped) as caught:
                services.run(
                    sys.executable, "-c", "raise SystemExit('no')", env={"X": "canary"}, data="canary"
                )
            self.assertNotIn("canary", str(caught.exception) + services.LOG.read_text())


if __name__ == "__main__":
    unittest.main()


class Upkeep(unittest.TestCase):
    def test_nightly_work_runs_once_a_night_and_retries_every_hour(self):
        def at(text):
            return datetime.fromisoformat(f"2030-05-{text}:00+00:00")

        self.assertTrue(upkeep.due({}, at("01T14:00")))
        done = {
            "tried": "2030-05-01T02:10:00+00:00",
            "done": "2030-05-01T02:20:00+00:00",
            "problem": "",
        }
        self.assertFalse(upkeep.due(done, at("01T23:59")))
        self.assertFalse(upkeep.due(done, at("02T01:59")))
        self.assertTrue(upkeep.due(done, at("02T02:05")))
        # A server that was off at night catches up when it is on.
        self.assertTrue(upkeep.due(done, at("03T09:00")))
        failed = done | {"tried": "2030-05-02T02:05:00+00:00", "problem": "share not mounted"}
        self.assertFalse(upkeep.due(failed, at("02T02:50")))
        self.assertTrue(upkeep.due(failed, at("02T03:05")))
        month = timedelta(days=upkeep.RENEW_DAYS)
        self.assertFalse(upkeep.due(done, at("30T03:00"), month))
        self.assertTrue(upkeep.due(done, at("31T03:00"), month))

    def test_a_job_is_reported_after_failing_twice_in_a_row(self):
        def tasks(*states):
            return [{"template_id": 7, "tpl_alias": "onboard", "status": s} for s in states]

        def failing(*states, scheduled=(7,)):
            return upkeep.failing_jobs(tasks(*states), scheduled)

        self.assertEqual(failing("error", "error", "success"), ["onboard"])
        self.assertEqual(failing("error", "success", "error"), [])
        self.assertEqual(failing("running", "error", "error"), ["onboard"])
        self.assertEqual(failing("error"), [])
        # Started by hand: the person who did sees it.
        self.assertEqual(failing("error", "error", scheduled=()), [])

    def test_a_service_that_does_not_run_is_named(self):
        rows = [
            "netbox running healthy",
            "worker exited",
            "runner running unhealthy",
            "ci restarting",
            "db-init exited",
        ]
        self.assertEqual(
            upkeep.down({"netbox", "worker", "runner", "ci", "oxidized"}, rows),
            {"ci": "restarting", "oxidized": "missing", "runner": "hanging", "worker": "exited"},
        )
        self.assertEqual(upkeep.down({"netbox"}, rows), {})

    def test_polling_that_falls_behind_is_not_a_few_dead_switches(self):
        self.assertEqual(upkeep.behind([60] * 100 + [9000] * 9, 2400), "")
        self.assertEqual(upkeep.behind([60, 9000, 9000], 2400), "")
        self.assertIn("40 of 100 switches", upkeep.behind([60] * 60 + [2401] * 40, 2400))

    def test_a_switch_without_a_configuration_is_named_after_a_day(self):
        start, since = datetime(2026, 1, 5, 12, tzinfo=UTC), {}

        def look(hours, **saved):
            now = start + timedelta(hours=hours)
            times = {name: start + timedelta(hours=at) for name, at in saved.items()}
            return upkeep.unsaved({"a", "b"}, times, since, now)

        self.assertEqual(look(0, a=0), "", "new, or Oxidized just restarted")
        self.assertEqual(look(25, a=23), "")
        self.assertIn("over a day: b.", look(27, a=23))
        self.assertEqual(look(28, a=23, b=28), "")
        self.assertEqual(since, {})
        self.assertEqual(look(60, a=23, b=58), "", "a is only now found late")

    def test_logins_nobody_changed_for_a_year_are_named(self):
        now = datetime(2026, 12, 1, tzinfo=UTC)
        stored = {
            "SolarWinds": "2025-11-01T10:00:00.123456789Z",
            "Meraki": "2026-11-01T10:00:00Z",
            "ION": "",
        }
        self.assertIn("SolarWinds (394 days)", upkeep.aged(stored, 365, now))
        self.assertNotIn("Meraki", upkeep.aged(stored, 365, now))
        self.assertEqual(upkeep.aged(stored, 0, now), "", "0 turns it off")

    def test_a_wrong_password_is_tried_on_three_switches_at_most(self):
        for answers, tried in (
            (["no"] * 9, 3),
            (["no", "no", "ok", *["no"] * 6], 9),
            (["away"] * 9, 9),
        ):
            with self.subTest(answers):
                asked = []

                def attempt(number, answers=answers, asked=asked):
                    asked.append(number)
                    return answers[number]

                result = steps.one_first(attempt, range(9), lambda answer: answer == "no")
                self.assertEqual(sorted(asked), list(range(tried)))
                self.assertEqual(result, answers[:tried] + [None] * (9 - tried))

    def test_jobs_nothing_runs_are_named(self):
        now = datetime(2026, 1, 5, 12, tzinfo=UTC)
        tasks = [
            {"tpl_alias": name, "status": state, "created": created}
            for name, state, created in (
                ("onboard", "waiting", "2026-01-05T10:59:00Z"),
                ("discover", "waiting", "2026-01-05T11:30:00Z"),
                ("backup_api", "running", "2026-01-05T08:00:00Z"),
            )
        ]
        self.assertEqual(upkeep.stuck(tasks, now), ["onboard"])

    def test_an_unmounted_share_is_never_mistaken_for_a_new_folder(self):
        with (
            tempfile.TemporaryDirectory() as share,
            patch.object(upkeep, "folder", lambda: share),
            patch.object(upkeep, "settings"),
            patch.object(upkeep, "restic") as restic,
            self.assertRaisesRegex(services.Stopped, "Is the share mounted"),
        ):
            upkeep.backup()
        restic.assert_not_called()

    def test_one_problem_does_not_hide_the_others(self):
        def stopped():
            raise services.Stopped("no login")

        self.assertEqual(upkeep.attempt(stopped), "no login")
        self.assertEqual(upkeep.attempt(lambda: None), "")
