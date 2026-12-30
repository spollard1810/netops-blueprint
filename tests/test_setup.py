import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stdout
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import yaml
from jinja2 import FileSystemLoader
from jinja2.sandbox import SandboxedEnvironment

from connectors.solarwinds import connector
from lab.swis import simulator
from netops import sections
from netops_inventory import onboard, source
from tools import review_setup
from tools.setup import connect, install, okta, push_login, services, starting, steps, upkeep

ROOT = Path(__file__).resolve().parents[1]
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
        self.approved = ""  # inventory/onboarding.yml as merged last
        for target, value in {
            (steps, "ROOT"): self.root,
            (steps, "PROGRESS"): self.root / "onboarding.json",
            (steps, "OXIDIZED"): self.root / "oxidized",
            (steps, "Vault"): lambda: self.store,
            (steps, "_approved"): lambda: (self.approved, yaml.safe_load(self.approved) or {}),
            (steps, "_docker_networks"): lambda wanted: None,
            (services, "FOUNDATION"): self.root,
            (services, "PROPOSERS"): self.root / "proposers.json",
            (services, "gitea"): lambda: SimpleNamespace(
                call=lambda method, path, missing: {"login": path.removeprefix("/users/")}
            ),
            (services.Settings, "path"): self.root / "compose.env",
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

    def approve(self, text):
        """What a merge of inventory/onboarding.yml leaves here."""
        self.approved = text
        services.save(self.root / steps.ONBOARDING, text, 0o644)

    def connect(self):
        self.assertTrue(self.take("networks", networks="192.0.2.0/24").ok)
        self.take("solarwinds", **self.login)
        self.assertTrue(self.take("solarwinds", **self.login, trust=True).ok)

    def test_networks_must_be_specific(self):
        for text, answer in (
            ("", "at least one"),
            ("192.0.2.7/24", "did you mean 192.0.2.0/24"),
            ("0.0.0.0/0", "far too large"),
            ("10.0.0.0/7", "far too large"),
            ("switches", "not a network"),
        ):
            result = self.take("networks", networks=text)
            self.assertFalse(result.ok)
            self.assertIn(answer, result.message)
        self.assertFalse((self.root / steps.ONBOARDING).exists())

    def test_smaller_scope_preserves_polling_credentials(self):
        path = services.settings.path
        path.write_text("COMPOSE_PROFILES=netdisco\n")
        config = {"discover_only": ["192.0.2.0/24"], "device_auth": [{"user": "reader$$"}]}
        services.settings.set(NETDISCO_WITH_CONFIGURATION=json.dumps(config))
        self.approve("management_networks: [192.0.2.0/24]\n")
        with patch.object(services, "compose") as compose:
            self.assertTrue(self.take("networks", networks="192.0.2.0/28").ok)
        self.assertEqual(compose.call_args.args[-1], "nd-backend")
        # Known devices are walked without a discovery, so every action gets the narrower list.
        narrowed = ("discover_only", "macsuck_only", "arpnip_only", "nbtstat_only")
        self.assertEqual(
            json.loads(services.settings.get("NETDISCO_WITH_CONFIGURATION")),
            config | dict.fromkeys(narrowed, ["192.0.2.0/28"]),
        )

    def test_settings_nobody_can_use_let_netdisco_contact_nothing(self):
        services.settings.path.write_text("COMPOSE_PROFILES=netdisco\n")
        allowed = {"discover_only": ["192.0.2.0/24"], "discover_no": []}
        services.settings.set(NETDISCO_WITH_CONFIGURATION=json.dumps(allowed))
        broad = self.root / "broad.yml"
        broad.write_text("management_networks: [10.0.0.0/7]\n")
        with patch.object(services, "compose"):
            with self.assertRaisesRegex(services.Stopped, "contacts nothing"):
                services.scope_of(broad)
            config = json.loads(services.settings.get("NETDISCO_WITH_CONFIGURATION"))
            # An empty list of the allowed means all to Netdisco; the denial is what stops it.
            self.assertEqual(config["devices_no"], ["0.0.0.0/0", "::/0"])
            self.assertEqual(config["macsuck_only"], [])
            services.polling_scope(["192.0.2.0/28"])
        config = json.loads(services.settings.get("NETDISCO_WITH_CONFIGURATION"))
        self.assertEqual((config["devices_no"], config["arpnip_only"]), ([], ["192.0.2.0/28"]))

    def test_scheduled_imports_need_a_range_a_person_set(self):
        self.connect()
        self.take("mapping")
        asked, account = STEP["import"].fields(self.session)
        self.assertEqual((account.name, account.default), ("account", ""))
        self.assertEqual(asked.default, "", "never suggested from what the source shows")
        with patch.object(services, "publish") as publish:
            for given in ("", "5", "many, more", "9000, 9001"):
                self.assertFalse(self.take("import", bounds_solarwinds=given).ok, given)
            for name in ("", "bootstrap"):  # nobody could tell who may not approve it
                with self.assertRaisesRegex(services.Stopped, "own account in Gitea"):
                    self.take("import", bounds_solarwinds="1, 100", account=name)
        publish.assert_not_called()
        self.assertIsNone(self.session.setting("import_bounds"))
        self.store["ion/read"] = {"client_id": "lab"}
        scope = "management_networks: [192.0.2.0/24]\n"
        with patch("tools.setup.install.schedules") as schedules:
            # Answered, but nobody approved it yet.
            self.session.keep(import_bounds={"solarwinds": [1, 100], "ion": [1, 5]})
            self.assertIn("SolarWinds, ION", self.take("start", alone=True).message)
            self.approve(scope + "import_bounds: {solarwinds: [1, 100]}\n")
            self.assertIn("for ION.", self.take("start", alone=True).message)
            self.approve(scope + "import_bounds: {solarwinds: [1, 100], ion: [1, 5]}\n")
            self.assertIn("existing-systems.md", self.take("start").message)
            with self.assertRaisesRegex(services.Stopped, "own account in Gitea"):
                self.take("start", alone=True)
            schedules.assert_not_called()
            self.assertTrue(self.take("start", alone=True, account="jdoe").ok)
        self.assertIn("onboard_ion", schedules.call_args.args[0])
        # Offered again to the same person, and never among the answers, which the next one sees.
        self.assertEqual(STEP["start"].fields(self.session)[1].default, "jdoe")
        self.assertNotIn("jdoe", steps.PROGRESS.read_text())

    def test_a_schedule_a_person_turned_on_stays(self):
        """An API integration has a job this screen does not know (docs/connectors.md)."""
        self.recurring()
        with patch.object(services, "publish", side_effect=self.merge) as publish:
            install.schedules(["discover", "hardware"], steps.SCHEDULES)
        self.assertEqual(publish.call_args.args[1], "Recurring jobs")
        self.assertEqual(upkeep.schedules(), ["api_devices", "discover", "hardware"])
        self.assertEqual(json.loads(self.noted.read_text()), {"bao_role_ids": {"read": "1"}})
        ((script, agree),) = [call.args for call in self.reviewed.call_args_list]
        self.assertEqual(script, "semaphore-objects.sh")
        # Turned on by that approval, so nobody is asked again; about anything else somebody is.
        schedule = '# semaphoreui_project_schedule.job["discover"] will be updated in-place'
        with patch.object(install, "agreed") as agreed:
            agree("Semaphore", [schedule])
            agreed.assert_not_called()
            agree("Semaphore", [schedule, "# semaphoreui_project.this will be destroyed"])
        agreed.assert_called_once_with("Semaphore", ["# semaphoreui_project.this will be destroyed"])
        # The same again proposes the same text, with whatever somebody wrote beside it.
        self.setting = "# ours\nschedules: [hardware, discover, api_devices]\n"
        with patch.object(services, "publish", side_effect=self.merge):
            install.schedules(["discover", "hardware"], steps.SCHEDULES)
        self.assertEqual(self.file.read_text(), self.setting)

    def recurring(self):
        """An installation whose jobs an older version turned on, and what Git has about them."""
        self.noted, self.file = self.root / "setup.tfvars.json", self.root / upkeep.SCHEDULES
        self.noted.write_text(
            '{"schedules": ["api_devices", "onboard_ion"], "bao_role_ids": {"read": "1"}}'
        )
        catalog = yaml.safe_load(upkeep.CATALOG.read_text(encoding="utf-8"))
        catalog["jobs"]["api_devices"] = {"schedule": "15 2 * * *"}
        (self.root / "catalog.yml").write_text(yaml.safe_dump(catalog), encoding="utf-8")
        self.setting = ""
        for target, name, value in (
            (install, "ROOT", self.root),
            (install, "TFVARS", self.noted),
            (upkeep, "ROOT", self.root),
            (upkeep, "TFVARS", self.noted),
            (upkeep, "CATALOG", self.root / "catalog.yml"),
            (install.yours, "setting", lambda path: self.setting),
        ):
            self.enterContext(patch.object(target, name, value))
        self.reviewed = self.enterContext(patch.object(install, "reviewed"))

    def merge(self, files, title, say=None):
        for path, text in files.items():
            services.save(self.root / path, text, 0o644)

    def test_no_schedule_is_turned_on_before_somebody_approved_it(self):
        self.recurring()
        with (
            patch.object(services, "publish", side_effect=services.Waiting("approve it")),
            self.assertRaises(services.Waiting),
        ):
            install.schedules(["discover"], steps.SCHEDULES)
        self.reviewed.assert_not_called()
        self.assertEqual(upkeep.schedules(), ["api_devices", "onboard_ion"], "what ran goes on")

    def test_jobs_an_older_version_turned_on_go_on_and_are_proposed_as_they_are(self):
        self.recurring()
        before = self.noted.read_text()
        with (
            patch.object(install.yours, "offer", return_value=4) as offer,
            redirect_stdout(io.StringIO()) as said,
        ):
            install._controller()
            install._recurring_in_git()
            self.assertEqual(self.noted.read_text(), before)
            ((files, _),) = [call.args for call in offer.call_args_list]
            self.assertEqual(upkeep.schedules(files[upkeep.SCHEDULES]), ["api_devices", "onboard_ion"])
            self.assertIn("Proposal 4", said.getvalue())
            offer.side_effect = services.Stopped("nobody said whose account")
            install._recurring_in_git()  # the installation is complete without it
            self.assertIn("nobody said whose account", said.getvalue())
            self.merge(files, "")
            install._recurring_in_git()
            self.assertEqual(offer.call_count, 2)
            install._controller()
        self.assertNotIn("schedules", json.loads(self.noted.read_text()))
        self.file.unlink()
        self.assertEqual(upkeep.schedules(), [], "an old note never comes back")

    def test_a_list_of_jobs_nobody_can_use_is_refused(self):
        for text in (
            "",
            "[discover]",
            "schedules: discover",
            "schedules: [[discover]]",
            "schedules: [discover]\nmore: 1",
            "schedules: [nothing]",
            "schedules: [intent]",
            "schedules: [",
        ):
            with self.subTest(text), self.assertRaisesRegex(services.Stopped, "schedules.yml needs"):
                upkeep.schedules(text)
        self.assertEqual(upkeep.schedules("schedules: []"), [])

    def test_backup_and_delivery_changes_are_independent_and_reversible(self):
        path = services.settings.path
        path.write_text("BACKUP_FOLDER=/mnt/offsite\nALERT_TEAMS_URL='https://old.invalid'\n")
        with (
            patch.object(upkeep, "alone", return_value=nullcontext()),
            patch.object(upkeep, "backup") as backup,
            patch.object(steps, "compose"),
            patch.object(steps.Safety, "try_alert", return_value="delivery failed"),
        ):
            self.assertFalse(self.take("safety", folder="").ok)
            self.assertFalse(self.take("safety", alerts="teams", url="https://new.invalid").ok)
            backup.assert_not_called()
            self.assertEqual(services.settings.get("ALERT_TEAMS_URL"), "'https://old.invalid'")
            self.assertEqual(steps.unattended({"safety": {}}), 0)
            self.assertEqual(services.settings.get("ALERT_TEAMS_URL"), "'https://old.invalid'")
            self.assertNotIn("old.invalid", steps.PROGRESS.read_text())
            backup.side_effect = services.Stopped("offline")
            with self.assertRaisesRegex(services.Stopped, "offline"):
                self.take("safety", alerts="none")
            self.assertEqual(services.settings.get("ALERT_TEAMS_URL"), "'https://old.invalid'")
            backup.side_effect = None
            self.assertEqual(steps.unattended({"safety": {"alerts": "none"}}), 0)
            self.assertEqual(services.settings.get("BACKUP_FOLDER"), "/mnt/offsite")
            self.assertEqual(services.settings.get("ALERT_TEAMS_URL"), "")

    def test_backups_stay_on_this_server_only_when_a_person_says_so(self):
        services.settings.path.write_text("BACKUP_FOLDER=\n")
        share = Path(
            tempfile.mkdtemp()
        )  # on the disk of the installation, like a share that is not mounted
        self.addCleanup(shutil.rmtree, share)

        def box():
            return next(f for f in STEP["safety"].fields(self.session) if f.name == "local")

        with (
            patch.object(upkeep, "ROOT", self.root),
            patch.object(upkeep, "alone", return_value=nullcontext()),
            patch.object(upkeep, "prepare"),
            patch.object(upkeep, "backup") as backup,
            patch.object(steps, "compose"),
        ):
            self.assertEqual((box().when, box().default), (("folder", ""), False))
            self.assertIn("tick local-only", self.take("safety").message)
            refused = self.take("safety", folder=str(share))
            self.assertIn("Is the share mounted?", refused.message)
            self.assertEqual(box().when, (), "asked although a folder is given")
            backup.assert_not_called()
            self.assertEqual(services.settings.get("BACKUP_FOLDER"), "")
            self.assertIn(
                "on this server only", self.take("safety", folder=str(share), local=True).message
            )
            self.assertIn("on this server only", self.take("safety", folder="", local=True).message)
            self.assertIn("this server only", upkeep.offsite(), "allowed, and still said")
            with patch.object(upkeep, "same_disk", return_value=False):
                elsewhere = self.take("safety", folder=str(share))
                self.assertEqual(upkeep.offsite(), "")
            self.assertNotIn("this server only", elsewhere.message)
        self.assertEqual(backup.call_count, 3)

    def test_a_test_alert_that_did_not_leave_is_seen(self):
        """The lines of Gatus' watchdog/alerting.go. It has no other way to say that an alert did not leave."""
        health = yaml.safe_load((ROOT / "deploy/compose/services/health.yaml").read_text("utf-8"))
        image = health["services"]["health"]["image"]
        self.assertIn(":v5.38.0@", image, "another Gatus: are these lines still the same there?")
        test = "[watchdog.handleAlertsToTrigger] {} key=upkeep_test"
        failed = test.format("Failed to send an alert for endpoint with") + ": dial tcp: no route\n"
        unset = (
            test.format("Not sending alert of type={} endpoint with")
            + " despite being TRIGGERED, because the provider wasn't configured properly\n"
        )
        sent = (
            test.format("Sending email alert because alert for endpoint with")
            + " with description='x' has been TRIGGERED\n"
        )
        other = unset.format("teams-workflows")
        for log, kind, answer in (
            (sent + other, "email", False),
            (sent + failed, "email", True),
            (unset.format("email") + other, "email", True),
            (unset.format("email"), "teams-workflows", False),
            (failed.replace("upkeep_test", "upkeep_jobs"), "email", False),
        ):
            with self.subTest(log=log, kind=kind):
                self.assertEqual(steps.undelivered(log, kind), answer)
        services.settings.path.write_text("COMPOSE_PROFILES=\n")
        for port in ("0", "65536", "99999", "smtp"):
            mail = {
                "to": "a@example.com",
                "sender": "b@example.com",
                "server": f"smtp.example.com:{port}",
            }
            self.assertIn("1 to 65535", self.take("safety", alerts="email", **mail).message)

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
            self.assertIsNone(self.session.setting("read_from_cloudvision"))
            here.append({"name": "leaf-01", "platform": "eos", "site": "Harbor"})
            result = self.take("cloudvision", **login, trust=True, switches="LEAF-01, Depot East")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(
            [row[:2] for row in result.rows], [("leaf-02", "by SSH"), ("leaf-01", "by CloudVision")]
        )
        self.assertEqual(self.session.setting("read_from_cloudvision"), ["LEAF-01", "Depot East"])
        self.assertEqual(set(self.store["cloudvision/read"]), {"url", "token", "fingerprint"})
        self.assertIn(TOKEN, (self.root / "oxidized/cloudvision").read_text())
        self.assertNotIn(TOKEN, (self.root / "onboarding.json").read_text())
        self.assertEqual(restarted, [("restart", "oxidized", "oxidized-trigger")])

    def test_a_meraki_key_is_tried_before_it_is_stored_and_its_devices_are_imported(self):
        self.connect()
        self.take("mapping")
        self.take("devices", names=["access-01"])
        self.session.done += ["logins", "ion", "import", "start"]
        sample = Path(steps.meraki.__file__).with_name("sample.json").read_text(encoding="utf-8")
        refused = ValueError("Meraki refused the API key.")
        with patch.object(steps.meraki, "read", side_effect=[refused, (json.loads(sample), [])]):
            self.assertIn("refused", self.take("meraki", api_key="canary").message)
            self.assertNotIn("meraki/read", self.store)
            result = self.take("meraki", api_key="canary")
        self.assertIn("sees 3 devices", result.message)
        self.assertEqual(result.rows[0][0], "HARBOR-AP-01")
        self.assertEqual(self.store["meraki/read"], {"api_key": "canary"})
        self.assertNotIn("canary", steps.PROGRESS.read_text())
        self.assertNotIn("import", self.session.done, "its devices are not in NetBox yet")
        asked = {field.name for field in STEP["import"].fields(self.session)}
        self.assertEqual(asked, {"bounds_solarwinds", "bounds_meraki", "account"})
        started = []
        address = steps.chosen(self.session)[0]["address"]
        jobs = SimpleNamespace(run=lambda project, job: started.append(job))
        with (
            patch.object(services, "publish") as publish,
            patch.object(steps, "Jobs", lambda: jobs),
            patch.object(steps, "_listed", lambda: {"access-01"}),
            patch.object(steps, "_backed_up", lambda: {"access-01"}),
            patch.object(steps, "_polled", lambda: {address: {"name": "access-01"}}),
        ):
            services.save(self.root / steps.MAPPING, "fields: {}\n", 0o644)
            done = self.take("import", bounds_solarwinds="1, 100", bounds_meraki="1, 9", account="jdoe")
        self.assertTrue(done.ok, done.message)
        self.assertEqual(started, ["onboard", "onboard_meraki", "discover"])
        proposed = yaml.safe_load(publish.call_args.args[0][steps.ONBOARDING])
        self.assertEqual(proposed["import_bounds"], {"solarwinds": [1, 100], "meraki": [1, 9]})
        self.assertEqual(proposed["management_networks"], ["192.0.2.0/24"])

    def switches(self, refuses=(), away=(), **others):
        """Eleven switches that accept SNMP; `others`: {name: fields}. Returns the addresses SSH was tried on."""
        here = [
            {"name": f"access-{n:02}", "address": f"192.0.2.{n}", "platform": "ios", "role": "access"}
            for n in range(1, 12)
        ]
        for device in here:
            device |= {"site": "harbor"} | others.get(device["name"].replace("-", "_"), {})
        tried = []

        def answers(address, user, secret, commands, known=""):
            tried.append((address, list(commands)))
            if address in away:
                return dict.fromkeys(
                    commands, ""
                ), "ssh: connect to host x port 22: Connection timed out"
            if address in refuses:
                return dict.fromkeys(commands, ""), "x@y: Permission denied (password)."
            config = f"hostname sw{address[-1]}\ninterface Vlan1\ninterface GigabitEthernet1/0/1\n"
            shown = {name: config if "running-config" in name else "ok" for name in commands}
            limited = {
                name: "Command authorization failed.\n" for name in commands if name in self.limits
            }
            return shown | limited, ""

        self.limits = ()
        for name, value in {
            "chosen": lambda session: here,
            "try_snmp": lambda address, login, per_vlan: ["sw", "Cisco IOS", ""],
            "ssh_answers": answers,
            "compose": lambda *args: None,
        }.items():
            patcher = patch.object(steps, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        services.settings.path.write_text("COMPOSE_PROFILES=\n")
        self.take("networks", networks="192.0.2.0/24")
        return tried

    def sign_in(self, **answers):
        v3 = {"snmp_user": "reader", "auth_password": "auth$word", "priv_password": "priv-word"}
        return self.take("logins", **v3 | {"ssh_user": "netops", "ssh_password": "canary"} | answers)

    def test_the_lines_come_before_the_login_that_uses_them(self):
        self.switches()
        shown = {
            "note": "n",
            "look": "show a",
            "add": "x <secret snmp-auth>",
            "check": "show b",
            "remove": "no x",
        }
        with (
            patch.object(connect, "Vault", lambda: self.store),
            patch.object(connect, "lines", return_value=shown) as lines,
        ):
            self.assertIn("letters and digits", self.take("connect", auth="short").message)
            self.assertEqual(self.store, {})
            result = self.take("connect", kind="ios", vrf="Mgmt-vrf", server="10.0.0.5")
        lines.assert_called_with("ios", "Mgmt-vrf", "10.0.0.5")
        self.assertTrue(result.ok, result.message)
        self.assertIn("sh setup.sh connect-config ios Mgmt-vrf", result.message)
        made = self.store["templates/write"]
        self.assertNotIn(made["snmp-auth"], result.message)
        self.assertNotIn(made["snmp-auth"], (self.root / "onboarding.json").read_text())
        result = self.sign_in(snmp_user="netops-snmp", auth_password="", priv_password="")
        self.assertTrue(result.ok, result.message)
        polling = json.loads(services.settings.get("NETDISCO_WITH_CONFIGURATION"))
        self.assertEqual(polling["device_auth"][0]["auth"]["pass"], made["snmp-auth"])

    def test_a_mistyped_switch_password_reaches_one_switch(self):
        every = {f"192.0.2.{n}" for n in range(1, 12)}
        tried = self.switches(refuses=every - {"192.0.2.1"}, away=["192.0.2.1"])
        result = self.sign_in()
        self.assertFalse(result.ok)
        # The first is away and says nothing about the password; the second refuses it, and that is the end.
        self.assertEqual([address for address, _ in tried], ["192.0.2.1", "192.0.2.2"])
        self.assertIn("another one refused", result.rows[2][3])
        self.assertEqual(self.store, {})

    def test_one_switch_without_the_account_does_not_keep_the_others_from_it(self):
        tried = self.switches(refuses=["192.0.2.1"])
        result = self.sign_in()
        self.assertEqual((result.ok, len(tried)), (False, 1))
        self.assertIn("only access-01 refuses it, try again", result.message)
        result = self.sign_in()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(tried[1][0], "192.0.2.2")
        self.assertEqual(self.store["devices/read"]["username"], "netops")

    def test_the_login_for_changes_is_never_taken_for_reading(self):
        tried = self.switches()
        self.store.put("devices/read", username="before", password="x", known_hosts="")
        self.store.put("devices/write", username="netops", password="x", known_hosts="")
        result = self.sign_in()
        self.assertIn("login for changes", result.message)
        self.assertEqual(
            (result.ok, tried, self.store["devices/read"]["username"]), (False, [], "before")
        )

    def test_only_a_login_some_switch_accepted_is_stored(self):
        by_cloud = {"platform": "eos"}
        everything = {f"access_{n:02}": by_cloud for n in range(1, 12)}
        away = []
        tried = self.switches(
            away=away, **everything | {"access_11": {"platform": "panos", "role": "firewall"}}
        )
        self.session.keep(read_from_cloudvision=True)
        self.store.put("devices/read", username="before", password="x", known_hosts="")
        result = self.sign_in()
        self.assertTrue(result.ok, result.message)
        self.assertIn("was not tried and not saved", result.message)
        self.assertEqual((tried, self.store["devices/read"]["username"]), ([], "before"))
        self.assertTrue(self.sign_in(ssh_user="", ssh_password="").ok)
        # access-01 answers by SNMP, which says nothing about the SSH login as long as no switch took it.
        self.session.keep(read_from_cloudvision=["access-01"])
        away += [f"192.0.2.{n}" for n in range(2, 11)]
        result = self.sign_in()
        self.assertIn("no device accepted both", result.message)
        self.assertEqual((result.ok, self.store["devices/read"]["username"]), (False, "before"))
        away.clear()
        self.assertTrue(self.sign_in().ok)
        self.assertIn("192.0.2.2", [address for address, _ in tried])
        self.assertEqual(self.store["devices/read"]["username"], "netops")
        self.assertFalse(self.sign_in(ssh_user="", ssh_password="").ok)

    def test_the_only_switch_read_by_ssh_is_tried_though_it_is_the_eleventh(self):
        tried = self.switches(**{f"access_{n:02}": {"platform": "eos"} for n in range(1, 11)})
        self.session.keep(read_from_cloudvision=True)
        self.assertTrue(self.sign_in().ok)
        self.assertEqual({address for address, _ in tried}, {"192.0.2.11"})

    def test_what_plans_need_is_tried_once_per_platform_and_only_named(self):
        tried = self.switches()
        self.limits = ("show startup-config", "show interfaces GigabitEthernet1/0/1")
        result = self.sign_in()
        self.assertTrue(result.ok, result.message)
        self.assertIn("access-01: show startup-config, show interfaces PORT.", result.message)
        more = [address for address, commands in tried if "dir flash:" in commands]
        self.assertEqual(more, ["192.0.2.1"])
        self.assertEqual(len(tried), 11, "ten switches, and the first one twice")
        self.limits = ("show inventory",)
        self.assertIn("may not run: show inventory", self.sign_in().rows[0][3])

    def test_snmp_settings_made_by_hand_stay(self):
        self.switches()
        kept = {"tag": "old-core", "user": "old", "auth": {"pass": "a$$b"}, "only": "192.0.2.9"}
        before = {"device_auth": [{"tag": "snmpv3", "user": "typo"}, kept], "bulkwalk_off": True}
        services.settings.set(
            NETDISCO_WITH_CONFIGURATION=json.dumps(before), NETDISCO_RO_COMMUNITY="old$$community"
        )
        result = self.sign_in(priv="AES-256")
        self.assertIn("Kept from before: SNMP login old-core, the v2c community", result.message)
        self.assertEqual(services.settings.get("NETDISCO_RO_COMMUNITY"), "old$$community")
        polling = json.loads(services.settings.get("NETDISCO_WITH_CONFIGURATION"))
        self.assertTrue(polling["bulkwalk_off"])
        self.assertEqual(
            [entry["tag"] for entry in polling["device_auth"]], ["snmpv3", "snmpv3-cisco", "old-core"]
        )
        self.assertEqual(
            (polling["device_auth"][0]["user"], polling["device_auth"][2]), ("reader", kept)
        )
        self.assertEqual(polling["device_auth"][0]["auth"]["pass"], "auth$$word", "for Compose")
        self.assertTrue(self.sign_in(snmp="v2c", community="new$one").ok)
        again = json.loads(services.settings.get("NETDISCO_WITH_CONFIGURATION"))
        self.assertEqual(again["device_auth"], polling["device_auth"])
        self.assertEqual(services.settings.get("NETDISCO_RO_COMMUNITY"), "new$$one")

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
        for refusal in (
            "% Authorization failed.\n",
            "Command authorization failed.\n",  # IOS with TACACS+ command authorization
            "\n> show inventory\n% Authorization denied for command 'show inventory' at line 1\n",
            "      ^\n% Invalid input detected at '^' marker.\n",  # a privilege level without it
        ):
            limited = good | {"show inventory": refusal}
            self.assertEqual(
                steps.read_ssh(limited, "")[0], "signed in, but may not run: show inventory"
            )
        # A router has no VTP; that says nothing about the login.
        router = good | {"show vtp status": "% Invalid input detected at '^' marker.\n"}
        self.assertEqual(steps.read_ssh(router, ""), ("", "sw1"))
        # Some switches hang up on a wrong password. Before the key exchange none was sent.
        closed = "Connection closed by 192.0.2.1 port 22\n"
        silent = dict.fromkeys(good, "")
        self.assertEqual(steps.read_ssh(silent, closed)[0], steps.REFUSED)
        early = "kex_exchange_identification: Connection closed by remote host\n" + closed
        self.assertEqual(steps.read_ssh(silent, early)[0], "no SSH connection")
        self.assertEqual(
            steps.read_ssh(silent | {"show version": "Cisco IOS\n"}, closed)[0], "no SSH connection"
        )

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

    def script(self, says):
        """What steps.SSH prints with an `ssh` that prints its arguments and then does `says`."""
        with tempfile.TemporaryDirectory() as bin_:
            ssh = Path(bin_, "ssh")
            ssh.write_text(f'#!/bin/sh\necho "$@"\n{says}\n')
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
        return done.stdout.splitlines()

    @unittest.skipUnless(os.name == "posix", "runs the shell script")
    def test_a_password_a_switch_refuses_is_sent_once(self):
        both = "Permission denied (publickey,keyboard-interactive,password)."
        asks = "Permission denied (publickey,keyboard-interactive)."
        away = "ssh: connect to host 192.0.2.1 port 22: Connection timed out"
        for says, methods in (
            (f'echo "x@192.0.2.1: {both}" >&2; exit 255', ["password"]),
            # EOS does not take the method "password", so the first sign-in sent none.
            (f'echo "x@192.0.2.1: {asks}" >&2; exit 255', ["password", "keyboard-interactive"]),
            (
                f'case "$*" in *=password*) echo "x@192.0.2.1: {asks}" >&2; exit 255 ;; esac',
                ["password", "keyboard-interactive", "keyboard-interactive"],
            ),
            (f'echo "{away}" >&2; exit 255', ["password"]),
            ('echo "Connection closed by 192.0.2.1 port 22" >&2; exit 255', ["password"]),
        ):
            with self.subTest(says):
                calls = [row for row in self.script(says) if "PreferredAuthentications=" in row]
                used = [row.partition("PreferredAuthentications=")[2].split()[0] for row in calls]
                self.assertEqual(used, methods)
                self.assertTrue(all("NumberOfPasswordPrompts=1" in row for row in calls))

    @unittest.skipUnless(os.name == "posix", "runs the shell script")
    def test_the_login_test_runs_every_command_with_the_old_methods_allowed(self):
        rows = self.script('echo "said by ssh" >&2')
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
        with steps.proposed(self.session) as file:
            only = onboard.start_with(file)
        held = steps.preview(self.session, only)["devices"]
        self.assertIn("not in start_with", next(d for d in held if d["name"] == "edge-01")["blocking"])
        self.assertTrue(self.take("devices", names=[]).ok)
        self.assertIsNone(self.session.setting("start_with"))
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
                self.assertEqual(
                    app.focused.id, "field-networks", "what is typed after a refusal goes there"
                )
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
                services.settings.path.write_text("BACKUP_FOLDER=/mnt/share\n")
                app.show(STEP["safety"])
                await settled()
                self.assertEqual(app.values()["alerts"], "none")
                self.assertEqual(app.values()["folder"], "/mnt/share")
                self.assertFalse(app.query_one("#field-url").parent.parent.display)
                self.assertFalse(app.query_one("#field-local").parent.parent.display)
                app.query_one("#field-folder", Input).value = ""
                await pilot.pause()
                self.assertTrue(app.query_one("#field-local").parent.parent.display)
                self.assertFalse(app.values()["local"])

        asyncio.run(drive())


class OktaInGitea(unittest.TestCase):
    """Gitea's Okta sign-in: made by its command line, except for what that cannot do or cannot keep secret."""

    def setUp(self):
        self.said, self.sources, self.settings = [], "ID\tName\tType\tEnabled\n", {}
        self.columns = [["cfg", "text"], ["is_active", "boolean"], ["name", "character varying"]]

        def inside(service, *command, env=None, data=None, user=None):
            self.said.append(((service, *command), env or {}, data or ""))
            if command[-1] == "list":
                return self.sources
            if "add-oauth" in command:
                self.sources += "3\tokta\tOAuth2\ttrue\n"
            if service == "postgres":
                state = "true" if "is_active = true" in data else "false"
                self.sources = re.sub(r"(okta\tOAuth2\t)\w+", rf"\g<1>{state}", self.sources)
            return ""

        settings = SimpleNamespace(set=lambda **values: self.settings.update(values))
        for name, value in {
            "inside": inside,
            "sql": lambda database, query: self.columns,
            "compose": lambda *args: self.said.append((args, {}, "")),
            "settings": settings,
            "web": lambda app: "https://netops.example",
            "installed": lambda: ["netbox", "gitea", "semaphore"],
        }.items():
            patcher = patch.object(okta, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def apply(self, secret):
        self.said.clear()
        okta._apply("https://okta.lab", {"gitea": ("0oa1", secret)} if secret else {}, {})
        return [" ".join(command) for command, _, _ in self.said]

    def test_the_client_secret_is_on_no_command_line(self):
        for secret, verb in (("canary'1$x", "add-oauth"), ("canary-2", "update-oauth --id 3")):
            commands = self.apply(secret)
            self.assertTrue(any(verb in command for command in commands), commands)
            self.assertFalse([command for command in commands if "canary" in command])
            self.assertEqual([env for _, env, _ in self.said if env], [{"OKTA_SECRET": secret}])
            self.assertNotIn("canary", "".join(data for _, _, data in self.said), "psql quotes it")
            self.assertEqual(okta._gitea_source(on=True), "3")
            self.assertIn("restart gitea", commands, "it reads the secret at start")
        commands = self.apply("")
        self.assertEqual((okta._gitea_source(), okta._gitea_source(on=True)), ("3", ""))
        self.assertFalse([command for command in commands if "oauth" in command])

    def test_an_unknown_table_is_refused_before_anything_changes(self):
        self.columns = [["cfg", "jsonb"], ["is_active", "boolean"], ["name", "character varying"]]
        with self.assertRaisesRegex(services.Stopped, "Nothing was changed"):
            self.apply("canary")
        self.assertEqual((self.said, self.settings), ([], {}))


class StartingConfiguration(unittest.TestCase):
    """It is for an empty switch. Pasted into one in use it would put back what people changed there."""

    def ask(
        self,
        text="hostname access-07\nntp server 10.0.0.1\nkey <secret tacacs>\n",
        backups="",
        name="access-07",
        **changes,
    ):
        device = {
            "id": 7,
            "name": "access-07",
            "status": {"value": "planned"},
            "tags": [],
            "primary_ip4": {"address": "10.0.0.7/24"},
        } | changes
        rows = {
            f"dcim/devices/?name={name}": [device],
            "extras/config-templates/?name=Starting%20configuration": [{"id": 1}],
        }
        rendered = Mock(return_value={"content": text})

        def call(method, path, body=None):
            return {"results": rows[path]} if method == "GET" else rendered(path)

        said = io.StringIO()
        with (
            patch.object(starting, "netbox", return_value=SimpleNamespace(call=call)),
            patch.object(starting, "inside", return_value=backups),
            patch.object(
                starting, "Vault", return_value=SimpleNamespace(get=lambda _: {"tacacs": "x"})
            ),
            redirect_stdout(said),
        ):
            try:
                starting.main(name)
            except services.Stopped as why:
                self.assertEqual(said.getvalue(), "")
                return str(why), rendered.call_count
        return said.getvalue(), rendered.call_count

    def test_an_empty_switch_gets_it(self):
        for status in ("planned", "staged"):
            said, _ = self.ask(status={"value": status}, backups="access-01.json\naccess-077.json\n")
            self.assertEqual(said, "hostname access-07\nntp server 10.0.0.1\nkey x\n\n")

    def test_a_switch_in_use_gets_none(self):
        for changes, why in (
            ({"status": {"value": "active"}}, "its status in NetBox is active"),
            ({"tags": [{"slug": "netbox-managed"}]}, "NetBox pushes to it"),
            ({"backups": "access-01.json\naccess-07.json\n"}, "there is a backup of it"),
            ({"backups": "access-07.json\n", "name": "ACCESS-07"}, "there is a backup of it"),
        ):
            said, rendered = self.ask(**changes)
            self.assertIn(why, said)
            self.assertIn("Read an archived configuration", said, "where its last configuration is")
            self.assertEqual(rendered, 0)

    def test_values_from_the_examples_are_named(self):
        said, _ = self.ask(
            "ntp server 10.0.0.1\nntp server 192.0.2.10\nip domain name example.internal\n"
        )
        self.assertIn("standards/contexts", said)
        self.assertEqual(
            said.splitlines()[1:], ["  ntp server 192.0.2.10", "  ip domain name example.internal"]
        )

    def test_a_company_without_tacacs_gets_the_local_login(self):
        env = SandboxedEnvironment(loader=FileSystemLoader(services.ROOT))
        env.filters |= sections.FILTERS
        address = SimpleNamespace(ip="10.0.0.7", prefixlen=24, netmask="255.255.255.0")
        port = SimpleNamespace(name="Vlan99")
        values = {
            "device": SimpleNamespace(
                primary_ip4=SimpleNamespace(address=address, assigned_object=port)
            ),
            "start": {
                "server": "10.0.0.5",
                "domain": "lab.test",
                "user": "localadmin",
                "gateway": "10.0.0.1",
            },
        }
        for platform, line in (
            ("ios", "aaa authentication login default local"),
            ("eos", "aaa authorization exec default local"),
        ):
            template = env.get_template(f"standards/start/{platform}.j2")
            for aaa in ({}, {"aaa": {}}, {"aaa": {"tacacs": []}}):
                lines = template.render(**values, **aaa).splitlines()
                self.assertIn(line, lines)
                self.assertFalse([text for text in lines if "tacacs" in text])


class ConnectSwitches(unittest.TestCase):
    """Lines for a switch in use: they add, and touch nothing that is somebody else's."""

    def lines(self, kind, server="10.0.0.5", vrf="", **more):
        env = SandboxedEnvironment(loader=FileSystemLoader(str(Path(__file__).resolve().parents[1])))
        env.filters |= sections.FILTERS
        template = env.get_template("standards/connect.j2")
        return sections.connect(lambda about: template.render(**about), kind, server, vrf, **more)

    def test_they_only_add_lines_of_our_own(self):
        for kind in sections.CONNECT:
            for vrf in ("", "Mgmt-vrf"):
                parts = self.lines(kind, vrf=vrf)
                for name in ("add", "remove"):
                    for line in parts[name].splitlines():
                        with self.subTest(kind, vrf=vrf, part=name, line=line):
                            self.assertRegex(
                                line,
                                r"^(configure( terminal)?|end| *exit)$|NETOPS|netops-snmp|10\.0\.0\.5",
                            )
                            self.assertNotRegex(
                                line, r"aaa|username|^line|^interface|archive|community|engine"
                            )
                self.assertNotRegex(parts["look"] + parts["check"], r"(?m)^(?!show ).")
                self.assertEqual("Mgmt-vrf" in parts["add"], bool(vrf) and kind not in ("aoscx", "aos"))
                self.assertEqual(
                    sorted(sections.SECRET.findall(parts["add"])), ["snmp-auth", "snmp-priv"]
                )
                self.assertNotIn("<secret", parts["remove"])

    def test_what_is_added_can_be_taken_away(self):
        for kind in sections.CONNECT:
            parts = self.lines(kind, vrf="Mgmt-vrf")
            removed = [line[3:] for line in parts["remove"].splitlines() if line.startswith("no ")]
            for line in parts["add"].splitlines():
                if line.startswith(("configure", "end", "exit", " ")):
                    continue
                with self.subTest(kind, line=line):
                    self.assertTrue(any(line.startswith(gone) for gone in removed), removed)

    def test_values_that_are_no_name_or_address_are_refused(self):
        for values in (
            {"server": "192.0.2.10"},
            {"server": ""},
            {"server": "0.0.0.0"},
            {"server": "10.0.0.5\nreload"},
            {"vrf": "a b"},
            {"vrf": "x\nreload"},
            {"user": "a\n"},
        ):
            with self.subTest(values), self.assertRaises(ValueError):
                self.lines("ios", **values)
        with self.assertRaisesRegex(ValueError, "ios"):
            self.lines("panos")

    def test_a_password_that_is_stored_stays(self):
        store = {"templates/write": {"tacacs": "t", "snmp-auth": "Old1Old1Old1"}}
        vault = SimpleNamespace(
            get=lambda path: store.get(path, {}), put=lambda path, **new: store.update({path: new})
        )
        with patch.object(connect, "Vault", lambda: vault):
            made = connect.store({"snmp-auth": "", "snmp-priv": ""})
            self.assertEqual(made["snmp-auth"], "Old1Old1Old1")
            self.assertRegex(made["snmp-priv"], r"^[A-Za-z][A-Za-z0-9]{23}$")
            self.assertEqual(store["templates/write"], made | {"tacacs": "t"})
            self.assertEqual(connect.store({}), made)
            self.assertEqual(connect.store({"snmp-auth": "New1New1New1"})["snmp-auth"], "New1New1New1")


def host_key(address, seed):
    """(known_hosts line, fingerprint) of a made-up key; `seed` tells keys apart."""
    blob = seed.encode()
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return f"{address} ssh-ed25519 {base64.b64encode(blob).decode()}", f"SHA256:{digest}"


class PushLogin(unittest.TestCase):
    """Only a switch whose host key a person verified gets the login and has its key stored."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name, "fingerprints")
        self.store = Store()
        self.switches, self.recorded, self.shows, self.refusing, self.tried = {}, [], {}, set(), {}
        self.switches_of_netbox = push_login.switches
        for target, name, value in (
            (push_login, "Vault", lambda: self.store),
            (push_login, "switches", lambda: self.switches),
            (push_login, "inside", lambda *command, **options: "\n".join(self.recorded)),
            (push_login, "ssh_answers", self.login),
            (push_login.getpass, "getpass", lambda prompt: "synthetic"),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("builtins.input", lambda prompt: "writer")
        patcher.start()
        self.addCleanup(patcher.stop)

    def login(self, address, user, password, commands, known):
        """A switch: it refuses an unknown host key and, if in `refusing`, the login. `shows` is the key it has."""
        self.tried[address] = known.splitlines()
        if address in self.shows and self.shows[address] not in self.tried[address]:
            return {}, "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @"
        if address in self.refusing:
            return {}, "writer@switch: Permission denied (password)."
        return {"show privilege": "Current privilege level is 15\n"}, ""

    def enroll(self, text=None):
        if text is not None:
            self.file.write_text(text, encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            push_login.main(*([] if text is None else [str(self.file)]))

    def stored(self, path="devices/write"):
        return self.store[path]["known_hosts"].splitlines()

    def test_only_verified_switches_that_accept_the_login_are_added(self):
        self.switches = {
            name: f"192.0.2.{n}" for n, name in enumerate(("good", "unlisted", "wrong", "refused"), 1)
        }
        keys = {name: host_key(address, name) for name, address in self.switches.items()}
        self.recorded = [line for line, _ in keys.values()]
        earlier = host_key("192.0.2.9", "earlier")[0]
        self.store.put("devices/read", username="reader", password="x", known_hosts=earlier + "\n")
        self.refusing = {"192.0.2.4"}
        self.enroll(
            f"# from the consoles\ngood {keys['good'][1]}\nrefused {keys['refused'][1]}\n"
            f"wrong {host_key('192.0.2.3', 'somebody else')[1]}\n"
        )
        self.assertEqual(set(self.tried), {"192.0.2.1", "192.0.2.4"})
        self.assertEqual(self.stored(), [keys["good"][0]])
        self.assertEqual(self.stored("devices/read"), [earlier, keys["good"][0]])

    def test_a_mistyped_password_reaches_one_switch(self):
        self.switches = {f"access-{n}": f"192.0.2.{n}" for n in range(1, 6)}
        known = "\n".join(host_key(address, name)[0] for name, address in self.switches.items())
        self.store.put("devices/write", username="writer", password="x", known_hosts=known)
        self.refusing = set(self.switches.values())
        with self.assertRaisesRegex(services.Stopped, "Nothing was stored"):
            self.enroll()
        self.assertEqual(set(self.tried), {"192.0.2.1"})
        # Signed in with too few rights: the password is right, so the others are tried.
        self.assertTrue(push_login._accepts("has privilege 1, a push needs 15"))
        self.assertIsNone(push_login._accepts("shows another host key than before"))

    def test_a_person_can_go_on_after_a_switch_without_the_account(self):
        self.switches = {f"access-{n}": f"192.0.2.{n}" for n in range(1, 4)}
        keys = [host_key(address, name)[0] for name, address in self.switches.items()]
        self.store.put("devices/write", username="writer", password="x", known_hosts="\n".join(keys))
        self.refusing = {"192.0.2.1"}
        with patch("builtins.input", side_effect=["writer", "y"]):
            self.enroll()
        self.assertEqual(set(self.tried), set(self.switches.values()))
        self.assertEqual(self.store["devices/write"]["password"], "synthetic")

    def test_every_page_of_switches_is_read(self):
        rows = [
            {"id": n, "name": f"sw-{n}", "primary_ip": {"address": f"10.0.{n // 256}.{n % 256}/24"}}
            for n in range(1, 2301)
        ]
        rows[4]["primary_ip"] = None

        def call(method, path):
            asked = parse_qs(urlsplit(path).query)
            self.assertEqual((asked["tag"], asked["status"]), (["netbox-managed"], ["active"]))
            left = [row for row in rows if row["id"] >= int(asked["start"][0])]
            size = min(int(asked["limit"][0]), 1000)
            return {"results": left[:size], "next": "more" if left[size:] else None}

        with patch.object(push_login, "netbox", lambda: SimpleNamespace(call=call)):
            found = self.switches_of_netbox()  # setUp replaced it
        self.assertEqual(len(found), 2299)
        self.assertEqual(found["sw-2300"], "10.0.8.252")

    def test_the_text_about_a_new_password_says_what_it_replaces(self):
        with redirect_stdout(io.StringIO()) as said:
            push_login.template_password("tacacs")
        self.assertEqual(self.store["templates/write"], {"tacacs": "synthetic"})
        for part in ("keeps it", "replaces whatever the switch has there", "One switch first"):
            self.assertIn(part, said.getvalue())

    def test_reader_keys_and_aliases_do_not_authorize_a_push(self):
        self.switches = {"first": "192.0.2.1", "second": "192.0.2.2"}
        line, mark = host_key("192.0.2.1,192.0.2.2", "one")
        self.store.put("devices/read", username="reader", password="x", known_hosts=line)
        with self.assertRaises(services.Stopped):
            self.enroll()
        self.assertEqual(self.tried, {})
        self.enroll(f"first {mark}\n")
        self.assertEqual(self.stored(), [host_key("192.0.2.1", "one")[0]])
        self.assertEqual(set(self.tried), {"192.0.2.1"})

    def test_a_changed_key_needs_its_own_verified_fingerprint(self):
        self.switches = {"access-01": "192.0.2.1"}
        (old, old_print), (new, new_print) = host_key("192.0.2.1", "old"), host_key("192.0.2.1", "new")
        self.store.put("devices/write", username="writer", password="x", known_hosts=old + "\n")
        self.recorded, self.shows = [new], {"192.0.2.1": new}
        for text in (None, f"access-01 {old_print}\n"):
            with self.subTest(file=text), self.assertRaises(services.Stopped):
                self.enroll(text)
            self.assertEqual((self.tried["192.0.2.1"], self.stored()), ([old], [old]))
        self.enroll(f"access-01 {new_print}\n")
        self.assertEqual(self.stored(), [new])

    def test_nothing_verified_or_an_unusable_file_tries_no_login_and_stores_nothing(self):
        self.switches = {"access-01": "192.0.2.1"}
        line, fingerprint = host_key("192.0.2.1", "recorded on first contact")
        self.recorded = [line]
        for text in (
            None,
            "",
            "# nothing yet\n",
            "access-01\n",
            f"access-01 {fingerprint}\naccess-02 yes\n",
        ):
            with self.subTest(file=text), self.assertRaises(services.Stopped):
                self.enroll(text)
        self.assertEqual((self.tried, self.store), ({}, {}))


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

    @unittest.skipUnless(sys.platform == "linux", "needs Linux file locks")
    def test_the_only_copy_of_the_passwords_survives_a_full_disk_and_two_writers(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "compose.env")
            path.write_text("A=1\nPASS=x\n")
            with patch.object(services.Settings, "path", path):
                with (
                    patch.object(services.os, "fsync", side_effect=OSError("No space left on device")),
                    self.assertRaises(OSError),
                ):
                    services.settings.set(A="2")
                self.assertEqual(path.read_text(), "A=1\nPASS=x\n")
                with ThreadPoolExecutor(8) as people:
                    list(people.map(lambda n: services.settings.set(**{f"K{n}": "x"}), range(40)))
                self.assertEqual(len(path.read_text().splitlines()), 42)
                path.write_text("")
                with self.assertRaisesRegex(services.Stopped, "is empty: restore it"):
                    services.settings.set(A="2")
                self.assertEqual(path.read_text(), "")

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


@unittest.skipUnless(os.name == "posix", "runs the shell script")
class Kept(unittest.TestCase):
    """What somebody switched off, or added, stays that way however often setup runs."""

    def setUp(self):
        self.said, self.made = io.StringIO(), []
        self.enterContext(redirect_stdout(self.said))

    def api(self, answers):
        """NetBox or Gitea: `answers` to GET by how the path starts; everything else is a change, which `made` keeps."""

        def call(method, path, body=None, missing=False):
            if method == "GET":
                return next(answer for start, answer in answers.items() if path.startswith(start))
            self.made.append((method, path, body))
            return {"id": 3, "enabled": False, "key": "k", "token": "t"}

        return call

    def test_a_permission_in_netbox(self):
        users = "users/permissions/?name="
        answers = {
            "core/object-types/": {"results": [{"app_label": "dcim", "model": "device"}]},
            "users/users/": {"results": [{"id": 1}]},
            users + "NetOps%20jobs:%20write": {"results": [{"id": 5, "enabled": False}]},
            users + "NetOps%20jobs:%20render": {"results": []},
            users: {"results": [{"id": 6, "enabled": True}]},
        }
        with (
            patch.object(install, "inside"),
            patch.object(install, "password", return_value="x"),
            patch.object(install, "_netbox_works", return_value=True),
            patch.object(install, "netbox", lambda: SimpleNamespace(call=self.api(answers))),
        ):
            install.inventory()
        self.assertIn(("PATCH", "users/permissions/5/"), [change[:2] for change in self.made])
        self.assertIn(("POST", "users/permissions/"), [change[:2] for change in self.made])
        self.assertFalse([body for _, _, body in self.made if "enabled" in body])
        self.assertEqual(self.said.getvalue().count("stays off"), 1)
        self.assertIn("'NetOps jobs: write' is switched off", self.said.getvalue())

    def test_a_data_source_its_login_and_its_webhook(self):
        hook = {"id": 8, "active": False}
        hook["config"] = {"url": "http://netbox:8080/api/core/data-sources/3/sync/"}
        off = {"results": [{"id": 3, "enabled": False}]}
        netbox = self.api({"/users/tokens/": {"results": []}, "/": off})
        with (
            patch.dict(os.environ, NETOPS_GITEA="http://gitea", NETBOX_INTERNAL="http://netbox:8080"),
            patch.object(review_setup, "netbox", netbox),
            patch.object(review_setup, "gitea", self.api({"/": [hook]})),
        ):
            review_setup.webhooks(review_setup.data_sources("t"), review_setup.sync_login())
        sent = [body for _, _, body in self.made if body]
        self.assertFalse([body for body in sent if "enabled" in body])
        self.assertEqual([body["active"] for body in sent if "active" in body], [False, False])
        self.assertFalse([path for _, path, _ in self.made if path.endswith("/sync/")])
        said = self.said.getvalue()
        self.assertEqual(said.count("stays off"), 5)
        store = Store()
        store["observed/read"] = {"token": "t"}
        with (
            patch.object(install, "script", return_value=said),
            patch.object(install, "Vault", lambda: store),
            patch.object(install, "stored", return_value="t"),
            patch.object(install, "settings", SimpleNamespace(get=lambda key: "1")),
            patch.object(install.yours, "tell_jobs"),
        ):
            install.config_views()
        shown = [line for line in self.said.getvalue().removeprefix(said).splitlines() if line]
        self.assertEqual(len(shown), 5, "setup shows each of them")
        self.assertTrue(all(line.startswith("    The ") for line in shown), shown)

    def test_netbox_reads_of_the_blueprint_only_the_standard(self):
        """It reads every file of the source again for each switch it renders."""
        rules = review_setup.IGNORE["Standards"]
        for theirs, sent in (("", rules), ("docs/*", None)):
            self.made.clear()
            row = {"id": 3, "enabled": True, "ignore_rules": theirs}
            with (
                patch.dict(os.environ, NETOPS_GITEA="http://gitea"),
                patch.object(review_setup, "netbox", self.api({"/": {"results": [row]}})),
            ):
                review_setup.data_sources("t")
            asked = {body["name"]: body.get("ignore_rules") for _, _, body in self.made if body}
            self.assertEqual(asked, {"Observed state": None, "Standards": sent}, "own rules stay")
        for path in ("standards/root.j2", "standards/platforms/ios.yml", "docs/scale.md", "lab/swis"):
            # As NetBox does it (core.models.DataSource._ignore).
            parts = (path, path.rpartition("/")[2])
            ignored = any(fnmatchcase(part, rule) for rule in rules.splitlines() for part in parts)
            self.assertEqual(ignored, not path.startswith("standards/"), path)

    def test_who_can_open_the_archive_of_configurations(self):
        with tempfile.TemporaryDirectory() as folder:
            admin, oxidized, env = (Path(folder, name) for name in ("admin", "oxidized", "compose.env"))
            env.write_text("AGE_RECIPIENTS=\n")
            for name in ("git-key", "git-key.pub"):
                services.save(oxidized / name, "ssh-ed25519 AAAA config-archive\n")
            store = Store()
            store.initialize, store.bao = lambda: None, lambda *args: "role\n"
            keys = SimpleNamespace(call=self.api({"/repos": [{"key": "ssh-ed25519 AAAA"}]}))
            for target, name, value in (
                (services.Settings, "path", env),
                (services, "ADMIN", admin),
                (install, "ADMIN", admin),
                (install, "OXIDIZED", oxidized),
                (install, "TFVARS", Path(folder, "tfvars.json")),
                (install, "gitea", lambda: keys),
                (install, "inside", lambda *args: "ssh-ed25519 HOST gitea"),
                (install, "script", lambda *args, **more: ""),
                (install, "_netbox_token", lambda *args: "token"),
                (install, "Vault", lambda: store),
            ):
                self.enterContext(patch.object(target, name, value))
            install.keys()
            own = services.settings.get("AGE_RECIPIENTS")
            self.assertRegex(own, "^age1")
            services.settings.set(AGE_RECIPIENTS=f"age1another {own}")
            (admin / "archive-age.pub").unlink()
            install.keys()
            self.assertEqual(services.stored("archive-age.pub"), own, "made again from the key")
            self.assertEqual(services.settings.get("AGE_RECIPIENTS"), f"age1another {own}")
            self.assertEqual(self.said.getvalue(), "")
            install.vault()
            self.assertEqual(store["archive/write"]["recipients"], f"age1another {own}")
            store["archive/write"]["recipients"] = "age1third"
            del store["archive/read"]
            install.vault()
            self.assertEqual(store["archive/write"]["recipients"], "age1third")
            self.assertRegex(store["archive/read"]["age_identity"], "^AGE-SECRET-KEY-")
            services.settings.set(AGE_RECIPIENTS="age1another")
            install.keys()
            self.assertEqual(services.settings.get("AGE_RECIPIENTS"), "age1another")
            self.assertIn("cannot read the configurations", self.said.getvalue())


@unittest.skipUnless(os.name == "posix", "runs the shell script")
class SetupScript(unittest.TestCase):
    """Parts of setup.sh, with stand-ins for the tools of the server."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name in ("bin", "state", "units"):
            (self.root / name).mkdir()
        self.root.chmod(0o755)
        self.log = self.root / "calls"
        (self.root / "os-release").write_text("ID=ubuntu\nVERSION_ID=24.04\nPRETTY_NAME=Ubuntu\n")

    def tool(self, name, body):
        path = self.root / "bin" / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n{body}\n')
        path.chmod(0o755)

    def docker(self, compose="2.40.3+ds1-0ubuntu1~24.04.1", buildx="0.30.1 0.30.1-0ubuntu1~24.04.1"):
        """What Ubuntu's packages and Docker's own print; "" is a tool that is not there."""
        self.tool(
            "docker",
            f"""case "$1 $2" in
  "compose version") [ -z '{compose}' ] && exit 1; echo 'Docker Compose version {compose}' ;;
  "buildx version") [ -z '{buildx}' ] && exit 1; echo 'github.com/docker/buildx {buildx}' ;;
esac""",
        )

    def does(self, name, path=None, proxy=""):
        """(status, what it printed, commands it started) of one function of setup.sh."""
        text = (ROOT / "setup.sh").read_text(encoding="utf-8")
        code = f"set -eu\nproxy={proxy}\nNO_PROXY=x\n"
        code += (
            'root=\nas_root() { "$@"; }\nsay() { echo "$*"; }\nfail() { echo "Stopped: $*"; exit 1; }\n'
        )
        for part in ("recent", "restarts", name):
            code += re.search(rf"^{part}\(\) \{{\n.*?^\}}\n", text, re.M | re.S)[0]
        code += name
        code = code.replace("/etc/systemd/system", str(self.root / "units"))
        code = code.replace("/etc/os-release", str(self.root / "os-release"))
        self.log.write_text("")
        done = subprocess.run(
            ["/bin/sh", "-c", code],
            cwd=self.root,
            env={"PATH": path or f"{self.root / 'bin'}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        return done.returncode, done.stdout + done.stderr, self.log.read_text().splitlines()

    def test_a_folder_the_containers_cannot_read_is_named_first(self):
        self.docker()
        self.tool("curl", "")  # the check runner of an older version has none
        (self.root / "state/restoring.json").touch()  # no look at space and ports
        (self.root / "deploy").mkdir(mode=0o755)
        self.assertEqual(self.does("suitable")[0], 0)
        for path, name in ((self.root / "deploy", "deploy"), (self.root, ".")):
            with self.subTest(name):
                path.chmod(0o700)
                status, said, _ = self.does("suitable")
                self.assertEqual(status, 1)
                self.assertIn(f"(closed: {name})", said)
                self.assertIn("chmod o+rx .", said)
                path.chmod(0o755)

    def test_a_timer_that_is_switched_off_stays_off(self):
        on = "systemctl enable --quiet --now netops-"
        started = [f"{on}upkeep.timer", f"{on}settings.timer"]
        self.tool("systemctl", 'case "$*" in "is-active --quiet netops-settings.timer") exit 3 ;; esac')
        for repeated in range(2):  # the second time this first installation had been cut off
            with self.subTest(repeated):
                status, said, calls = self.does("timer")
                self.assertEqual((status, said), (0, ""))
                self.assertEqual([call for call in calls if call.startswith(on)], started)
        (self.root / "state/installed").touch()
        status, said, calls = self.does("timer")
        self.assertEqual((status, [call for call in calls if call.startswith(on)]), (0, []))
        self.assertEqual(said.count("stays off"), 1)
        self.assertIn("sudo systemctl enable --now netops-settings.timer", said)
        (self.root / "units/netops-upkeep.timer").unlink()  # one that a newer version brings
        self.assertIn(started[0], self.does("timer")[2])

    def test_a_docker_that_is_too_old_is_named_before_anything_happens(self):
        scripts = "".join(f.read_text(encoding="utf-8") for f in (ROOT / "automation").glob("*.sh"))
        self.assertIn(" --env-from-file ", scripts, "what needs Compose 2.34")
        self.tool("curl", "exit 22")
        (self.root / "state/restoring.json").touch()  # not empty: the size and the ports do not matter
        for compose, buildx, named in (
            ("v2.33.1", "v0.30.1 abc", "compose 2.34 or later, this server has 2.33.1"),
            ("2.40.3", "0.16.2 abc", "buildx 0.17 or later, this server has 0.16.2"),
            ("v5.7.0", "v0.17.0 abc", ""),
            ("v2.34.0", "", ""),
        ):
            with self.subTest(compose=compose, buildx=buildx):
                self.docker(compose, buildx)
                status, said, _ = self.does("suitable")
                self.assertEqual(status, 1 if named else 0, said)
                self.assertIn(named, said)
        self.docker()
        self.assertEqual(self.does("suitable")[:2], (0, ""))

    def test_another_proxy_restarts_docker_and_waits_for_what_was_running(self):
        """The upgrade that follows asks Gitea at once."""
        self.tool("systemctl", "")
        self.tool("sleep", "")
        self.tool(
            "docker",
            """case "$*" in
  "ps -q --filter health=starting") [ "$(grep -c "docker ps" "$0.log" 2> /dev/null)" -ge 3 ] || echo c1 ;;
  "compose version") echo 'Docker Compose version 2.40.3' ;;
  "buildx version") echo 'github.com/docker/buildx 0.30.1' ;;
esac""".replace('"$0.log"', f'"{self.log}"'),
        )
        restart = "systemctl restart docker"
        calls = self.does("packages", proxy="http://proxy.example.com:3128")[2]
        self.assertEqual(calls[calls.index(restart) + 1 :].count("sleep 5"), 2)
        self.assertNotIn(restart, self.does("packages", proxy="http://proxy.example.com:3128")[2])
        # On an installed server a job may be at work on a switch.
        env = self.root / "state/foundation/compose.env"
        env.parent.mkdir()
        env.touch()
        self.tool("sh", '[ "$1" != automation/foundation.sh ]')
        status, _, calls = self.does("packages", proxy="http://other.example.com:3128")
        self.assertTrue(any(call.startswith("sh automation/foundation.sh idle ") for call in calls))
        self.assertNotIn(restart, calls, "that is up to the script, which waits first")
        self.assertNotEqual(status, 0, "and when the job does not end, setup stops")

    def test_a_missing_buildx_is_installed(self):
        for name in ("systemctl", "apt-get"):
            self.tool(name, "")
        self.docker(buildx="")
        status, said, calls = self.does("packages")
        self.assertRegex("\n".join(calls), "apt-get .* install .*docker-buildx")
        self.assertEqual(status, 1)
        self.assertIn("needs Docker buildx 0.17 or later, this server has none", said)
        self.docker()
        status, _, calls = self.does("packages")
        self.assertEqual((status, [call for call in calls if "apt-get" in call]), (0, []))

    def test_onboarding_and_timers_wait_for_a_complete_installation(self):
        """The answers of the onboarding are what tells an upgrade from a first installation that goes on."""
        shutil.copyfile(ROOT / "setup.sh", self.root / "setup.sh")
        python = self.root / "state/venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\necho "$*"\n')
        python.chmod(0o755)

        def does(action):
            done = subprocess.run(
                ["/bin/sh", "setup.sh", action],
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
            )
            return done.returncode, (done.stdout + done.stderr).strip()

        status, said = does("onboard")
        self.assertEqual(status, 1)
        self.assertIn("nothing is installed yet, or not all of it: run sh setup.sh", said)
        for timer in ("upkeep", "sync"):
            self.assertEqual(does(timer), (0, ""))
        for made in ("installed", "onboarding.json"):
            with self.subTest(made):
                (self.root / "state" / made).touch()
                self.assertEqual(does("onboard"), (0, "Continue in a terminal: sh setup.sh onboard"))
                for timer in ("upkeep", "sync"):
                    self.assertEqual(does(timer), (0, f"-m tools.setup {timer}"))
                (self.root / "state" / made).unlink()

    def test_a_missing_curl_is_not_a_closed_firewall(self):
        self.tool("uname", "echo x86_64")
        status, said, _ = self.does("suitable", path=str(self.root / "bin"))
        self.assertEqual(status, 1)
        self.assertIn("curl is missing. Install it first: sudo apt-get install curl", said)


class CollectionSource(unittest.TestCase):
    """automation/galaxy.sh against a source that is down, then against its replacement."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / "calls"
        self.log.write_text("")
        for folder in ("automation", "bin"):
            (self.root / folder).mkdir()
        shipped = Path(__file__).resolve().parents[1] / "automation"
        shutil.copyfile(shipped / "galaxy.sh", self.root / "automation" / "galaxy.sh")
        listed = f"{hashlib.sha256(b'Synthetic.').hexdigest()}  ./README.md\n"
        files = hashlib.sha256(listed.encode()).hexdigest()
        pins = (
            f"collections:\n  - {{name: acme.demo, version: 1.0.0, files: {files}, tag: acme/demo@v}}\n"
        )
        (self.root / "automation" / "collections.yml").write_text(pins)
        self.tool("sleep", "exit 0")

    def tool(self, name, body):
        path = self.root / "bin" / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def source(self, url):
        (self.root / "automation" / "galaxy.url").write_text(url + "\n")

    def place(self, folder):
        """The one collection of the list, as an installation leaves it."""
        path = folder / "ansible_collections" / "acme" / "demo"
        path.mkdir(parents=True)
        info = {"namespace": "acme", "name": "demo", "version": "1.0.0", "dependencies": {}}
        (path / "MANIFEST.json").write_text(json.dumps({"collection_info": info}))
        (path / "FILES.json").write_text("{}")
        (path / "README.md").write_text("Synthetic.")

    def galaxy(self, *args):
        path = f"{self.root / 'bin'}:{os.environ['PATH']}"
        return subprocess.run(
            ["sh", "automation/galaxy.sh", *args],
            cwd=self.root,
            env={"PATH": path, "HOME": str(self.root), "LC_ALL": "C.UTF-8"},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def stubs(self, up="mirror.invalid", answer="503"):
        """A curl and an ansible-galaxy that reach only one server, and record what they were asked."""
        for name, failed in (
            ("curl", f"printf ' {answer}'"),
            ("ansible-galaxy", f"echo '(HTTP Code: {answer},'"),
        ):
            self.tool(
                name,
                f'case "$*" in *--offline*) ;; *) echo "{name} $*" >> "{self.log}" ;; esac\n'
                f"""case "$*" in *https://{up}/*|*--offline*) echo '"available_versions"' ;; *) {failed}; exit 22 ;; esac""",
            )

    def calls(self):
        return self.log.read_text().splitlines()

    def test_an_outage_stops_and_only_the_reviewed_address_moves_the_source(self):
        self.stubs(up="another.invalid")
        self.source("https://mirror.invalid/")
        for args in (("check",), ("download", "first"), ("install", "installed")):
            done = self.galaxy(*args)
            self.assertNotEqual(done.returncode, 0, args)
            self.assertNotIn("github.com", done.stdout + done.stderr)
        # One check, one download and five installation attempts, none of them anywhere else.
        self.assertEqual(len(self.calls()), 7)
        for call in self.calls():
            self.assertIn("https://mirror.invalid/", call)

        self.log.write_text("")
        self.stubs()
        self.place(self.root / "installed")
        for args in (("check",), ("install", "installed")):
            done = self.galaxy(*args)
            self.assertEqual(done.returncode, 0, done.stderr)
        self.galaxy("download", "second")
        self.assertEqual(len(self.calls()), 3)
        for call in self.calls():
            self.assertIn("https://mirror.invalid/", call)
            self.assertNotIn("galaxy.ansible.com", call)
        # A new download is never mixed into an earlier one.
        self.assertNotEqual(self.galaxy("download", "second").returncode, 0)
        self.assertEqual(len(self.calls()), 3)

    def test_the_check_passes_without_galaxy_only_when_it_is_down_and_github_answers(self):
        self.source("https://galaxy.ansible.com/")
        for up, answer, passes in (
            ("github.com", "503", True),
            ("github.com", "000", True),
            ("github.com", "403", False),
            ("nothing.invalid", "503", False),
        ):
            with self.subTest(up=up, answer=answer):
                self.stubs(up, answer)
                done = self.galaxy("check")
                self.assertEqual(done.returncode == 0, passes, done.stderr)
                self.assertEqual("release tags on github.com" in done.stdout, passes)
                self.assertEqual("GALAXY SOURCE BLOCKED" in done.stderr, not passes)
        self.tool("curl", "echo maintenance")
        self.assertIn("not_galaxy_api", self.galaxy("check").stderr)

    def test_an_ambiguous_or_credentialed_address_reaches_nothing(self):
        self.stubs()
        for url in (
            "http://mirror.invalid/",
            "https://mirror.invalid",
            "https://token@mirror.invalid/",
            "https://mirror.invalid/?from=/",
            "https://mirror.invalid/\nhttps://galaxy.ansible.com/",
        ):
            self.source(url)
            for args in (("check",), ("download", "new"), ("install", "installed")):
                self.assertEqual(self.galaxy(*args).returncode, 1, (url, args))
        self.assertEqual(self.calls(), [])

    @unittest.skipUnless(shutil.which("ansible-galaxy"), "needs the locked ansible-core")
    def test_a_copy_elsewhere_on_the_host_does_not_hide_an_outage(self):
        """The real client, with a closed local port as the source."""
        self.source("https://127.0.0.1:1/")
        self.place(self.root / ".ansible" / "collections")
        self.assertNotEqual(self.galaxy("install", "installed").returncode, 0)
        # The same copy in the destination is kept without the source, so the client does read it.
        self.place(self.root / "installed")
        done = self.galaxy("install", "installed")
        self.assertEqual(done.returncode, 0, done.stderr)


class Restarts(unittest.TestCase):
    """Automatic restarts of services that stopped answering, against Docker as upkeep sees it."""

    HANGING = "running unless-stopped unhealthy"
    HEALTHY = "running unless-stopped healthy"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.notes = Path(folder.name) / "upkeep.json"
        self.now = datetime(2030, 5, 1, 12, tzinfo=UTC)
        self.state = {"netbox": self.HEALTHY, "worker": self.HANGING}
        self.config = {name: {"restart": "unless-stopped"} for name in self.state}
        self.listed = {}  # what `ps -a` still says, when it changed since
        self.broken = set()  # services whose restart fails
        self.restarted, self.written = [], []
        for name, value in (
            ("NOTES", self.notes),
            ("compose", self.compose),
            ("run", self.inspect),
        ):
            patcher = patch.object(upkeep, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def compose(self, *args, **kwargs):
        match args:
            case ("config", *_):
                return json.dumps({"services": self.config})
            case ("ps", "-q", name):
                return "" if self.state[name].startswith("exited") else name
            case ("ps", "-a", *_):
                rows = (self.state | self.listed).items()
                return "\n".join(" ".join([name, *s.split()[::2]]) for name, s in rows)
            case ("ps", *_):
                return "\n".join(f"{name} {s.split()[-1]}" for name, s in self.state.items())
            case ("restart", "--no-deps", name):
                written = json.loads(self.notes.read_text())["restarts"]
                self.written.append({key: len(row["attempts"]) for key, row in written.items()})
                if name in self.broken:
                    raise services.Stopped("the daemon refused")
                self.restarted.append(name)
                return ""
        raise AssertionError(args)

    def inspect(self, *command, **kwargs):
        return self.state[command[-1]]

    def heal(self, hours=0):
        """One run of upkeep: nothing but the file is left of the runs before."""
        notes = json.loads(self.notes.read_text()) if self.notes.exists() else {}
        said = upkeep.heal(notes, self.now + timedelta(hours=hours), patience=0)
        upkeep.record(notes)
        return said

    def test_a_service_that_stays_hanging_is_restarted_three_times_and_then_only_reported(self):
        said = [self.heal(run / 4) for run in range(6)]
        self.assertEqual(self.restarted, ["worker"] * 3)
        self.assertEqual(self.written, [{"worker": 1}, {"worker": 2}, {"worker": 3}])
        self.assertIn("after 3 restarts", said[-1])
        self.heal(24 * 30)
        self.assertEqual(len(self.restarted), 3, "time alone does not allow another one")

    def test_only_a_full_day_of_health_allows_restarts_again(self):
        for hour in range(8):
            self.state["worker"] = self.HANGING if hour % 2 == 0 else self.HEALTHY
            self.heal(hour)
        self.assertEqual(len(self.restarted), 3, "answering for a while does not start the count over")
        self.state["worker"] = "running unless-stopped starting"
        self.heal(20)
        self.state["worker"] = self.HEALTHY
        self.heal(21)
        self.assertEqual(self.heal(44), "")
        self.state["worker"] = self.HANGING
        self.heal(44.5)
        self.assertEqual(len(self.restarted), 3, "healthy for 23 hours since it was last not")
        self.state["worker"] = self.HEALTHY
        self.heal(45)
        self.heal(69)
        self.state["worker"] = self.HANGING
        self.heal(70)
        self.assertEqual(len(self.restarted), 4)

    def test_what_somebody_stopped_paused_or_switched_off_is_not_restarted(self):
        for state in (
            "exited unless-stopped unhealthy",
            "paused unless-stopped unhealthy",
            "running no unhealthy",
        ):
            with self.subTest(state):
                self.state["worker"] = state
                self.assertIn("worker is", self.heal())
        # Stopped between the listing and the restart.
        self.state["worker"] = "exited unless-stopped unhealthy"
        self.listed = {"worker": self.HANGING}
        self.heal()
        # Not one of those that are meant to keep running.
        self.state["worker"], self.listed = self.HANGING, {}
        self.config["worker"] = {"restart": "no"}
        self.heal()
        self.assertEqual(self.restarted, [])
        self.assertEqual(json.loads(self.notes.read_text())["restarts"], {})

    def test_a_service_that_only_restarts_is_named_also_when_it_runs_for_a_moment(self):
        self.state["worker"] = "running unless-stopped healthy"
        self.listed = {"worker": "restarting unless-stopped"}
        with patch.object(upkeep.time, "sleep", side_effect=lambda _: self.listed.clear()):
            self.assertEqual(self.heal(), "worker is restarting")

    def test_services_only_a_waiting_version_has_are_not_missed(self):
        self.state = {"netbox": self.HEALTHY, "worker": "exited unless-stopped unhealthy"}
        self.config["runner-2"] = {"restart": "unless-stopped"}
        self.assertIn("runner-2 is missing", self.heal())
        with patch.object(install, "waits", return_value=True):
            said = self.heal()
        self.assertNotIn("runner-2", said)
        self.assertIn("worker is", said)

    def test_a_build_that_changed_nothing_makes_no_new_image(self):
        said = (ROOT / "automation/foundation.sh").read_text(encoding="utf-8")
        self.assertLess(said.index("export BUILDX_NO_DEFAULT_ATTESTATIONS=1"), said.index("dc build"))

    def test_one_failed_restart_does_not_keep_another_service_from_its_own(self):
        self.state["netbox"] = self.HANGING
        self.broken = {"netbox"}
        said = [self.heal(run) for run in range(5)]
        self.assertEqual(self.restarted, ["worker"] * 3)
        self.assertIn("restarting netbox failed: the daemon refused", said[0])
        self.assertEqual(self.written[-1], {"netbox": 3, "worker": 3}, "a failed one counts too")

    def test_a_restart_that_cannot_be_written_down_is_not_made(self):
        with patch.object(upkeep, "record", side_effect=OSError("No space left on device")):
            said = upkeep.heal({}, self.now, patience=0)
        self.assertEqual(self.restarted, [])
        self.assertIn("No space left", said)

    def test_what_shares_a_network_follows_only_while_it_runs(self):
        self.config["netbox"]["depends_on"] = {"worker": {"restart": True}}
        self.heal()
        self.assertEqual(self.restarted, ["worker", "netbox"])
        self.restarted.clear()
        self.state["netbox"] = "exited unless-stopped healthy"
        self.heal()
        self.assertEqual(self.restarted, ["worker"])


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
        self.assertEqual(upkeep.behind([], 2400), "")
        for ages in ([9000], [9000, 9000]):
            self.assertIn("no switch was read over SNMP for 40 minutes", upkeep.behind(ages, 2400))
        self.assertIn("40 of 100 switches", upkeep.behind([60] * 60 + [2401] * 40, 2400))

    def test_a_switch_without_a_configuration_is_named_after_a_day(self):
        start, since = datetime(2026, 1, 5, 12, tzinfo=UTC), {}

        def look(hours, **saved):
            now = start + timedelta(hours=hours)
            times = {name: start + timedelta(hours=at) for name, at in saved.items()}
            self.said = io.StringIO()
            with redirect_stdout(self.said):
                return upkeep.unsaved({"a", "b"}, times, since, now)

        self.assertEqual(look(0, a=0), "", "new, or Oxidized just restarted")
        self.assertEqual(look(25, a=23), "")
        self.assertIn("from 1 of 2 switches", look(27, a=23))
        self.assertIn("over a day: b\n", self.said.getvalue())
        self.assertEqual(look(28, a=23, b=28), "")
        self.assertEqual(since, {})
        self.assertIn("from 1 of 2 switches", look(60, a=23, b=58))
        self.assertIn("over a day: a\n", self.said.getvalue())
        self.assertEqual(look(61, a=61, b=58), "")

    def test_initial_mac_collection_has_a_deadline_and_recovers(self):
        now, notes = datetime(2026, 1, 1, tzinfo=UTC), {}
        with (
            patch.object(
                upkeep.settings,
                "get",
                side_effect={"COMPOSE_PROFILES": "netdisco", "NETDISCO_MAX_AGE": "2400"}.get,
            ),
            patch.object(upkeep, "sql", return_value=[["192.0.2.1", ""]]) as sql,
        ):
            self.assertEqual(upkeep.polling(notes, now), "")
            self.assertIn("first MAC", upkeep.polling(notes, now + timedelta(minutes=41)))
            sql.return_value = [["192.0.2.1", "1"]]
            self.assertEqual(upkeep.polling(notes, now + timedelta(minutes=42)), "")
            self.assertFalse(notes["initial_mac"])

    def test_a_job_netbox_repeats_that_stays_away_is_named_the_second_time(self):
        rows = [
            ["Endpoint sync", "3", "3500"],
            ["Device list", "3", "3700"],
            ["Archive", "1440", "90000"],
        ]
        notes = {}
        with (
            patch.object(upkeep.settings, "get", return_value="netbox,git"),
            patch.object(upkeep, "sql", side_effect=lambda database, query: rows),
        ):
            self.assertEqual(upkeep.netbox_jobs(notes), "", "the server may just have started")
            self.assertRegex(upkeep.netbox_jobs(notes), "says why: Device list$")
            rows = [["Device list", "3", "60"]]
            self.assertEqual(upkeep.netbox_jobs(notes), "")
        with patch.object(upkeep.settings, "get", return_value="git"):
            self.assertEqual(upkeep.netbox_jobs({}), "", "no NetBox here")

    def test_open_branches_that_did_not_come_along_are_named(self):
        said = io.StringIO()
        with (
            patch.object(install, "inside", return_value="x loaded\nOPEN work is Pending migrations\n"),
            redirect_stdout(said),
        ):
            install._branches()
        self.assertIn("work is Pending migrations", said.getvalue())

    def test_enabled_schedule_missing_never_run_and_recovered(self):
        now, last = datetime(2026, 1, 1, tzinfo=UTC), {}
        wanted = {"discover": "*/15 * * * *", "backup_api": "10 2 * * *"}
        active = dict.fromkeys(wanted)
        self.assertEqual(upkeep._overdue(wanted, active, last, now), [])
        late = now + timedelta(minutes=31)
        self.assertIn("discover", upkeep._overdue(wanted, active, last, late)[0])
        active["discover"] = late
        self.assertEqual(upkeep._overdue(wanted, active, last, late), [])
        del active["backup_api"]
        self.assertIn("schedule missing", upkeep._overdue(wanted, active, last, late)[0])
        self.assertEqual(upkeep._overdue({}, {}, last, late), [])
        self.assertFalse(last)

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

    def test_every_login_of_another_system_is_watched_and_named_a_month_before_a_year_is_over(self):
        paths = upkeep.credentials.load()["paths"]
        made_here = {
            *("netbox/read", "netbox/write", "netbox/journal", "agreed/write", "netdisco/read"),
            *("netdisco/queue", "observed/read", "settings/propose", "archive/write"),
        }
        # These two stay until somebody changes them: they are in switches and recorders.
        self.assertEqual(
            paths.keys() - upkeep.BORROWED.keys(),
            made_here | {"templates/write", "recorders/{recorder}"},
        )
        when = (datetime.now(UTC) - timedelta(days=331)).isoformat()
        store = SimpleNamespace(stored_at=lambda path: when if path in stored else "")
        stored = {"cloudvision/read", "api-inventory/read"}
        listed = {"paths": paths | {"api-inventory/read": {}}}
        with (
            patch.object(upkeep, "Vault", lambda: store),
            patch.object(upkeep.credentials, "load", return_value=listed),
            patch.object(services.Settings, "get", return_value=""),
        ):
            said = upkeep.ages()
        self.assertTrue(said.endswith(": CloudVision (331 days), api-inventory/read (331 days)"), said)

    def test_a_wrong_password_is_tried_on_one_switch(self):
        for answers, tried in (
            (["no"] * 9, 1),
            (["away", "away", *["no"] * 7], 3),  # a switch that is away says nothing about the password
            (["away", "ok", *["no"] * 7], 9),
            (["away"] * 9, 9),
        ):
            with self.subTest(answers):
                asked = []

                def attempt(number, answers=answers, asked=asked):
                    asked.append(number)
                    return answers[number]

                result = steps.one_first(attempt, range(9), {"ok": True, "no": False}.get)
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

    def test_all_backup_data_is_read_once_a_month(self):
        made = '{"message_type":"summary","snapshot_id":"' + "a" * 64 + '"}\n'
        read = set()
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(upkeep, "STAGE", Path(folder, "stage")),
            patch.object(upkeep, "folder", lambda: folder),
            patch.object(upkeep, "settings"),
            patch.object(upkeep, "Vault"),
            patch.object(upkeep, "databases", return_value=[]),
            patch.object(upkeep, "inside"),
            patch.object(upkeep, "_volumes", return_value=[]),
            patch.object(upkeep, "restic", return_value=made) as restic,
            patch.object(upkeep, "datetime") as clock,
        ):
            Path(folder, "config").touch()
            for day in range(31):
                clock.now.return_value = datetime(2030, 1, 15) + timedelta(days=day)
                self.assertEqual(upkeep.attempt(upkeep.backup), "", "nothing to report")
                verb, *_, part = restic.call_args.args
                self.assertEqual(verb, "check", "after everything else")
                read.add(part)
            self.assertEqual(upkeep.backup(upgrade=True), "a" * 64)
        self.assertEqual(read, {f"{part}/30" for part in range(1, 31)})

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
        self.assertEqual(upkeep.attempt(lambda: [][0]), "list index out of range")
        self.assertEqual(upkeep.attempt(lambda: None), "")


if __name__ == "__main__":
    unittest.main()
