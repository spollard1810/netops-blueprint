"""No migration on an unreviewed target, stale release, or reused acceptance decision."""

import base64
import json
import unittest
from unittest.mock import Mock, patch

from tools.setup import migration, okta, yours
from tools.setup.services import Stopped


class Migration(unittest.TestCase):
    def setUp(self):
        self.rule = dict(
            required_approvals=1,
            dismiss_stale_approvals=True,
            enable_push=False,
            block_admin_merge_override=True,
            enable_status_check=True,
        )
        self.target = "https://git.example.org/company/settings"
        self.decision = dict(acceptance="CHG-102", approval="CHG-103", target=self.target)
        self.enterContext(patch.object(migration, "git", return_value="current"))
        self.api = self.enterContext(patch.object(migration, "gitea")).return_value

    def reply(self, decision, *, revision="current", **rule):
        encoded = base64.b64encode(json.dumps({"github": decision}).encode()).decode()
        self.api.call.side_effect = [
            self.rule | rule,
            {"commit": {"id": revision}},
            {"type": "file", "content": encoded},
        ]

    def test_no_login_or_copy_on_unapproved_migration(self):
        with patch("getpass.getpass") as token, patch.object(yours, "connect") as move:
            for decision, options in (
                (None, {}),
                (self.decision | {"approval": "CHG-102"}, {}),
                (self.decision | {"target": self.target + "2"}, {}),
                (self.decision, {"revision": "behind"}),
                (self.decision, {"enable_push": True}),
                (self.decision, {"required_approvals": 0}),
                (self.decision, {"block_admin_merge_override": False}),
            ):
                self.reply(decision, **options)
                with self.subTest(options=options), self.assertRaises(Stopped):
                    yours.main(["github", self.target])
            token.assert_not_called()
            move.assert_not_called()

    def test_github_approval_never_enables_an_identity_migration(self):
        self.reply(self.decision)
        with (
            patch.object(
                okta, "answers", return_value=("https://id.example.org", {"gitea": ("client", "")})
            ),
            patch.object(okta, "_check") as contact,
        ):
            with self.assertRaises(Stopped):
                okta.on()
            contact.assert_not_called()

    def test_protection_required_before_cutover(self):
        self.reply(self.decision)
        destination = Mock(remote=self.target + ".git")
        destination.call.return_value = None
        with (
            patch.object(yours, "GitHub", return_value=destination),
            patch.object(yours, "home"),
            patch.object(yours, "fetch"),
            patch.object(yours, "git", return_value=""),
            patch.object(yours, "save") as save,
            patch.object(yours.settings, "set") as activate,
        ):
            with self.assertRaisesRegex(Stopped, "remains authoritative"):
                yours.connect(self.target, "")
            save.assert_not_called()
            activate.assert_not_called()

    def test_every_part_of_the_protection_counts(self):
        reviews = {"required_approving_review_count": 1, "dismiss_stale_reviews": True}
        # Without it somebody could push to another one's proposal and approve that alone.
        reviews["require_last_push_approval"] = True
        for missing in (None, *reviews):
            self.reply(self.decision)
            rule = {
                "required_pull_request_reviews": {k: v for k, v in reviews.items() if k != missing},
                "required_status_checks": {"contexts": [yours.STATUS]},
                "enforce_admins": {"enabled": True},
            }
            destination = Mock(remote=self.target + ".git")
            destination.call.return_value = rule
            with (
                self.subTest(missing=missing),
                patch.object(yours, "GitHub", return_value=destination),
                patch.object(yours, "home"),
                patch.object(yours, "fetch"),
                patch.object(yours, "git", return_value=""),
                patch.object(yours, "save"),
                patch.object(yours, "tell_jobs"),
                patch.object(yours.settings, "set") as activate,
            ):
                if missing:
                    with self.assertRaisesRegex(Stopped, "remains authoritative"):
                        yours.connect(self.target, "t")
                else:
                    yours.connect(self.target, "t")
                self.assertEqual(activate.called, not missing)

    def test_missing_authoritative_main_never_copies_or_activates_cached_settings(self):
        self.reply(self.decision)
        destination = Mock(remote=self.target + ".git")
        with (
            patch.object(yours, "GitHub", return_value=destination),
            patch.object(yours, "home", return_value=Mock(kind="github")),
            patch.object(yours, "fetch", return_value=False),
            patch.object(yours, "git") as git,
            patch.object(yours.settings, "set") as activate,
        ):
            with self.assertRaisesRegex(Stopped, "No current settings"):
                yours.connect(self.target, "")
            with self.assertRaisesRegex(Stopped, "No current settings"):
                yours.disconnect()
            git.assert_not_called()
            activate.assert_not_called()

    def test_return_never_overwrites_divergent_settings(self):
        with (
            patch.object(yours, "home", return_value=Mock(kind="github")),
            patch.object(yours, "fetch"),
            patch.object(yours, "Gitea"),
            patch.object(yours, "git") as git,
            patch.object(yours, "tree", side_effect=["a", "b"]),
            patch.object(yours.settings, "set") as change,
        ):
            with self.assertRaisesRegex(Stopped, "Reconcile"):
                yours.disconnect()
            change.assert_not_called()
            self.assertFalse(any(c.args[0] == "push" for c in git.call_args_list))
