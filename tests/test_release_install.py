"""What the installation lifecycle gate refuses: lost logins, unintended accounts, unreviewed upgrades."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lab import release_install as gate


def save(state, name, text):
    path = state / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class Credentials(unittest.TestCase):
    def test_lost_or_replaced_logins_are_found_and_never_shown(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state = Path(temp.name)
        env = "PG_ADMIN=synthetic-db\nOPENBAO_SEAL_KEY=synthetic-seal\nCOMPOSE_PROFILES=git\n"
        save(state, "foundation/compose.env", env)
        save(state, "foundation/admin/netbox-token", "synthetic-token")
        save(state, "foundation/admin/netbox-admin", "synthetic-password")
        save(state, "foundation/admin/openbao.lock", "")
        before = gate.kept_files(state)

        # What a later stage of the installation may do: add a login, turn a profile on.
        save(state, "foundation/admin/netdisco-admin", "synthetic-other")
        save(state, "foundation/compose.env", env.replace("=git", "=git,syslog"))
        self.assertEqual(gate.lost(before, gate.kept_files(state)), [])

        save(state, "foundation/admin/netbox-token", "another-token")
        (state / "foundation/admin/netbox-admin").unlink()
        save(state, "foundation/compose.env", env.replace("synthetic-seal", "another-seal"))
        after = gate.kept_files(state)
        self.assertEqual(
            gate.lost(before, after),
            [
                "compose.env:OPENBAO_SEAL_KEY",
                "foundation/admin/netbox-admin",
                "foundation/admin/netbox-token",
            ],
        )
        self.assertNotRegex(json.dumps([before, after]), "synthetic|another")


class Accounts(unittest.TestCase):
    def test_only_the_platforms_own_accounts_and_the_named_reviewer(self):
        found = {platform: list(names) for platform, names in gate.ACCOUNTS.items()}
        gate.check_accounts(found)
        found["Gitea"] = sorted([*found["Gitea"], "lab-operator", "lab-reviewer"])
        gate.check_accounts(found, "lab-reviewer")
        with self.assertRaisesRegex(SystemExit, "lab-reviewer"):
            gate.check_accounts(found)
        found["Gitea"] = gate.ACCOUNTS["Gitea"]
        found["NetBox"] = found["NetBox"][1:]
        with self.assertRaisesRegex(SystemExit, "admin"):
            gate.check_accounts(found)


class Gitea:
    def __init__(self, refusal):
        self.refusal = refusal

    def call(self, method, path, body=None):
        if method == "GET":
            return [{"number": 3, "head": {"ref": "version-abc", "sha": "a" * 40}}]
        if self.refusal:
            raise gate.s.Stopped(self.refusal)
        return None


class Approval(unittest.TestCase):
    def review(self, checks, refusal):
        reviewer = gate.Reviewer()
        with (
            patch.object(gate.s, "gitea", return_value=Gitea(refusal)),
            patch.object(gate.s, "check_state", return_value=checks),
            patch.object(gate.release_review, "approve", return_value="lab-reviewer") as approve,
        ):
            reviewer()
        return reviewer, approve

    def test_nothing_is_approved_before_its_checks_passed(self):
        self.review("pending", "")[1].assert_not_called()

    def test_a_merge_without_approval_fails_the_gate(self):
        with self.assertRaisesRegex(SystemExit, "without an independent approval"):
            self.review("success", "")

    def test_the_exact_commit_is_approved_once_merging_was_refused_for_it(self):
        self.review("success", "405 Please try again later")[1].assert_not_called()
        reviewer, approve = self.review("success", "405 Does not have enough approvals")
        approve.assert_called_once_with("network/blueprint", 3, "a" * 40)
        self.assertEqual(reviewer.approved, {3: "lab-reviewer"})


if __name__ == "__main__":
    unittest.main()
