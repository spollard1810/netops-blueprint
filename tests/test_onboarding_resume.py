"""The onboarding left half way: what a step could not check or nobody approved yet stays out, what was answered before
stays in."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
import yaml

from tools.setup import services, steps

STEP = {step.id: step for step in steps.STEPS}


class Store(dict):
    """OpenBao without OpenBao."""

    def put(self, path, **fields):
        self[path] = fields

    def get(self, path):
        return dict(super().get(path, {}))


class Resume(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store()
        self.restarted = []
        self.approved = ""  # inventory/onboarding.yml as merged last
        for target, value in {
            (steps, "ROOT"): self.root,
            (steps, "PROGRESS"): self.root / "onboarding.json",
            (steps, "OXIDIZED"): self.root / "oxidized",
            (steps, "Vault"): lambda: self.store,
            (steps, "compose"): lambda *args: self.restarted.append(args),
            (steps, "_approved"): lambda: (self.approved, yaml.safe_load(self.approved) or {}),
            (steps, "_docker_networks"): lambda wanted: None,
            (steps, "cloudvision"): SimpleNamespace(
                load_mapping=lambda folder: None,
                read=lambda fields: ([], []),
                records=lambda rows, fields: [],
            ),
            (services, "FOUNDATION"): self.root,
            (services, "compose"): lambda *args: self.restarted.append(args),
            (services.Settings, "path"): self.root / "compose.env",
        }.items():
            patcher = patch.object(*target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        services.settings.path.write_text("COMPOSE_PROFILES=netdisco\n")
        self.poll()

    def poll(self, *networks):
        """What Netdisco may contact so far."""
        services.settings.set(NETDISCO_WITH_CONFIGURATION='{"discover_no":[]}')
        services.polling_scope(list(networks))
        self.restarted.clear()

    def approve(self, text):
        """What a merge of inventory/onboarding.yml leaves here."""
        self.approved = text
        services.save(self.root / steps.ONBOARDING, text, 0o644)

    def live(self):
        """What the services read, and where Netdisco may go."""
        polling = json.loads(services.settings.get("NETDISCO_WITH_CONFIGURATION"))
        return (self.root / steps.ONBOARDING).read_text("utf-8"), polling["discover_only"]

    def networks(self, *wanted):
        step, session = STEP["networks"], steps.Session()
        answers, fields = {"networks": ", ".join(wanted)}, step.fields(session)
        result = step.run(session, answers)
        self.assertTrue(result.ok, result.message)
        session.finish(step, answers, fields)
        return result.message

    def test_a_wider_network_counts_once_it_is_approved(self):
        before = "# reviewed\nmanagement_networks: [192.0.2.0/25]\nsite_owner: source\n"
        self.approve(before)
        self.poll("192.0.2.0/25")
        wider = ["192.0.2.0/25", "198.51.100.0/24"]
        self.assertIn("once somebody else has approved", self.networks(*wider))
        self.assertEqual(self.live(), (before, ["192.0.2.0/25"]))
        self.assertEqual(self.restarted, [], "nothing changed for the poller")
        # The answer is still there after a restart, for the checks of the next steps and for the proposal.
        session = steps.Session()
        self.assertEqual(session.setting("management_networks"), wider)
        self.assertEqual(STEP["networks"].fields(session)[0].default, ", ".join(wider))
        with steps.proposed(session) as file:
            self.assertEqual([str(n) for n in steps.onboard.networks(file)], wider)
        # A later answer waits with it, for they are one proposal.
        self.assertFalse(session.keep(start_with=["access-01"]))
        self.assertEqual(self.live()[0], before)
        with patch.object(services, "publish") as publish:
            steps.publish(session, "Onboarding")
        text = publish.call_args.args[0][steps.ONBOARDING]
        proposed = yaml.safe_load(text)
        self.assertEqual(proposed["management_networks"], wider)
        self.assertEqual((proposed["start_with"], proposed["site_owner"]), (["access-01"], "source"))
        self.approve(text)
        self.assertEqual(steps.Session().settings(), text)

    def test_a_smaller_network_counts_at_once(self):
        self.approve("management_networks: [192.0.2.0/24, 198.51.100.0/24]\n")
        self.networks("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
        self.assertEqual(self.live()[1], ["192.0.2.0/24", "198.51.100.0/24"])
        self.assertNotIn("approved", self.networks("192.0.2.0/28"))
        text, polled = self.live()
        self.assertEqual(yaml.safe_load(text)["management_networks"], ["192.0.2.0/28"])
        self.assertEqual(polled, ["192.0.2.0/28"])
        self.assertEqual(steps.Session().unapproved(), {})

    def test_before_the_first_approval_nothing_is_contacted(self):
        self.assertIn("no device by itself", self.networks("192.0.2.0/24"))
        self.assertFalse((self.root / steps.ONBOARDING).exists())
        polling = json.loads(services.settings.get("NETDISCO_WITH_CONFIGURATION"))
        self.assertEqual(polling["devices_no"], ["0.0.0.0/0", "::/0"])

    def test_an_answer_ends_when_somebody_changed_the_same_line_in_git(self):
        self.approve("management_networks: [192.0.2.0/25]\n")
        self.networks("192.0.2.0/24")
        self.approve("management_networks: [198.51.100.0/24]\nsite_owner: netbox\n")
        session = steps.Session()
        self.assertEqual(session.setting("management_networks"), ["198.51.100.0/24"])
        self.assertEqual(session.settings(), self.approved)

    def test_a_proposal_that_still_waits_is_found_again(self):
        self.networks("192.0.2.0/24")
        session = steps.Session()
        with patch.object(services, "publish", side_effect=services.Waiting("approve it")) as publish:
            for _ in range(2):
                with self.assertRaises(services.Waiting):
                    steps.publish(session, "Onboarding")
                session = steps.Session()
        first, second = (call.args[0] for call in publish.call_args_list)
        self.assertEqual(first, second)

    def test_cloudvision_that_cannot_be_checked_leaves_the_settings_alone(self):
        self.approve("management_networks: [192.0.2.0/24]\nread_from_cloudvision: [Depot]\n")
        path = self.root / steps.ONBOARDING
        before = path.read_text("utf-8")
        solarwinds = {"url": "https://orion.invalid:17774", "username": "lab", "password": "x"}
        self.store.put("solarwinds/read", **solarwinds)
        answers = {"server": "cvp.invalid", "token": "canary", "switches": "all"}

        # A new session has to ask SolarWinds for the chosen switches again, and it is away.
        with (
            patch.object(steps, "_ask_solarwinds", side_effect=requests.ConnectionError),
            self.assertRaises(requests.ConnectionError),
        ):
            STEP["cloudvision"].run(steps.Session(), answers)
        self.assertEqual(path.read_text("utf-8"), before)

        # A name that names nothing must not stay: every later step would refuse the file.
        with patch.object(steps, "chosen", return_value=[]), self.assertRaises(ValueError):
            STEP["cloudvision"].run(steps.Session(), answers | {"switches": "-"})
        self.assertEqual(path.read_text("utf-8"), before)

        # A failed secret write must not publish the scope, even temporarily, or rewrite operator comments.
        before = "# reviewed\n" + before
        self.approve(before)
        with (
            patch.object(steps, "chosen", return_value=[]),
            patch.object(self.store, "put", side_effect=services.Stopped("sealed")),
            self.assertRaisesRegex(services.Stopped, "sealed"),
        ):
            STEP["cloudvision"].run(steps.Session(), answers)
        self.assertEqual(path.read_text("utf-8"), before)
        self.assertEqual(self.store, {"solarwinds/read": solarwinds})
        self.assertFalse((self.root / "oxidized").exists())
        self.assertEqual(self.restarted, [])

    def test_a_mapping_that_was_not_previewed_is_put_back(self):
        path = self.root / steps.MAPPING
        before = "fields:\n  room: custom.Room\n"
        services.save(path, before, 0o644)
        session = steps.Session()
        session.memory["nodes"] = ([], ["custom.Plant", "custom.Room"])
        answers = {"site": "custom.Plant"}

        # The management networks were never entered, so there is nothing to preview against.
        with self.assertRaisesRegex(services.Stopped, "management networks first"):
            STEP["mapping"].run(session, answers)
        self.assertEqual(path.read_text("utf-8"), before)

        services.save(self.root / steps.ONBOARDING, "management_networks: []\n", 0o644)
        self.assertFalse(STEP["mapping"].run(session, answers).ok)
        self.assertEqual(path.read_text("utf-8"), before)
        if os.name == "posix":  # the containers read it
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_interrupted_progress_write_leaves_last_completed_answers(self):
        step = STEP["ion"]
        session = steps.Session()
        fields = step.fields(session)
        session.finish(step, {"client_id": "reader"}, fields)

        def interrupt(path, text, mode):
            services.save(path, text[:5], mode)
            raise KeyboardInterrupt

        with patch.object(steps, "save", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            session.finish(step, {"client_id": "pending"}, fields)
        self.assertEqual(steps.Session().answer("ion", "client_id"), "reader")

    def test_skipping_later_keeps_the_answers_and_never_the_secret(self):
        step = STEP["ion"]
        session = steps.Session()
        fields = step.fields(session)
        answers = {"client_id": "reader", "client_secret": "canary", "tsg_id": "42"}
        session.finish(step, answers, fields)

        steps.Session().finish(step, {}, [])

        resumed = steps.Session()
        self.assertEqual(resumed.answers["ion"], {"client_id": "reader", "tsg_id": "42"})
        self.assertIn("ion", resumed.done)
        self.assertNotIn("canary", steps.PROGRESS.read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
