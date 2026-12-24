import tempfile
import unittest
from pathlib import Path

from netops_inventory import approval

ACCESS = """people:
  jane: {operator: jane, privileged: jane-adm}
  joe: {operator: joe}
  ann: {operator: ann, privileged: ann-adm}
"""


class Approval(unittest.TestCase):
    def ask(self, authors, approver, setting=None):
        with tempfile.TemporaryDirectory() as folder:
            settings, access = Path(folder, "onboarding.yml"), Path(folder, "access.yml")
            line = f"change_approval: {setting}\n" if setting else ""
            settings.write_text(f"management_networks: [192.0.2.0/24]\n{line}", encoding="utf-8")
            access.write_text(ACCESS, encoding="utf-8")
            return approval.refusal(authors, approver, settings, access)

    def test_nobody_approves_their_own_change_not_even_with_their_other_account(self):
        for authors, approver, allowed in (
            ({"joe"}, "jane-adm", True),
            ({"jane"}, "jane-adm", False),
            ({"joe", "Jane"}, "jane-adm", False),
            ({"admin"}, "admin", False),
            ({"admin"}, "ann-adm", True),
        ):
            with self.subTest(authors=authors, approver=approver):
                self.assertEqual(self.ask(authors, approver) == "", allowed)
        self.assertIn("same_person", self.ask({"jane"}, "jane-adm"), "names the way out")

    def test_a_pilot_with_one_person(self):
        self.assertEqual(self.ask({"jane"}, "jane-adm", "same_person"), "")

    def test_a_typing_error_opens_nothing(self):
        with self.assertRaisesRegex(ValueError, "change_approval"):
            self.ask({"joe"}, "ann-adm", "nobody")


if __name__ == "__main__":
    unittest.main()
