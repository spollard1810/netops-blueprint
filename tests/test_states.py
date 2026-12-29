import re
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "packages/inventory"))
from netops_inventory import states  # noqa: E402

NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)
LATELY, LONG_AGO = NOW - timedelta(hours=25), NOW - timedelta(days=4)


class States(unittest.TestCase):
    def after(self, snmp=None, backup=None, managed=False, before=None, sure=(True, True)):
        return states.state(snmp, backup, managed, before, NOW, sure)

    def test_an_imported_switch_moves_on_as_it_answers(self):
        self.assertEqual(self.after(), "pre_config")
        self.assertEqual(self.after(snmp=LATELY, before="pre_config"), "partial")
        self.assertEqual(self.after(backup=LATELY, before="pre_config"), "partial")
        self.assertEqual(self.after(LATELY, LATELY, before="partial"), "netops_ready")
        self.assertEqual(self.after(LATELY, LATELY, True, "netops_ready"), "netops_managed")
        self.assertEqual(self.after(LATELY, LATELY, False, "netops_managed"), "netops_ready")

    def test_one_that_was_ready_is_never_told_to_paste_its_lines_again(self):
        for before in ("netops_ready", "netops_managed", "no_answer"):
            self.assertEqual(self.after(LATELY, LONG_AGO, before=before), "no_answer")
            self.assertEqual(self.after(before=before), "no_answer")
        self.assertEqual(self.after(LONG_AGO, LONG_AGO), "no_answer")
        self.assertEqual(self.after(managed=True), "no_answer")
        self.assertEqual(self.after(LATELY, LATELY, before="no_answer"), "netops_ready")

    def test_one_that_answered_once_is_never_called_new(self):
        self.assertEqual(self.after(snmp=LONG_AGO, before="partial"), "no_answer")
        self.assertEqual(self.after(backup=LONG_AGO, before="pre_config"), "no_answer")
        self.assertEqual(self.after(before="partial"), "no_answer")

    def test_one_that_was_renamed_lacks_only_its_backup(self):
        for before in ("netops_ready", "no_answer", "partial"):
            self.assertEqual(self.after(snmp=LATELY, before=before), "partial")

    def test_while_a_collector_stands_still_no_switch_is_called_silent(self):
        for sure in ((False, True), (False, False)):
            for before in ("netops_ready", "partial", "no_answer", "pre_config", None):
                with self.subTest(before=before, sure=sure):
                    self.assertEqual(self.after(LONG_AGO, None, before=before, sure=sure), before)
            self.assertEqual(
                self.after(LONG_AGO, LATELY, True, "netops_managed", sure), "netops_managed"
            )
            self.assertEqual(self.after(None, LATELY, before="pre_config", sure=sure), "partial")
            self.assertEqual(self.after(before="pre_config", sure=sure), "pre_config")
            self.assertEqual(self.after(LATELY, LATELY, before="no_answer", sure=sure), "netops_ready")
        # Netdisco works, so its silence counts, whatever Oxidized does.
        self.assertEqual(
            self.after(LONG_AGO, LATELY, before="netops_ready", sure=(True, False)), "no_answer"
        )

    def test_a_collector_is_judged_by_the_newest_it_read(self):
        old = [LONG_AGO, NOW - timedelta(hours=3)]
        self.assertFalse(states.working("Netdisco", old, NOW))
        self.assertTrue(states.working("Oxidized", old, NOW))
        self.assertTrue(states.working("Netdisco", [*old, NOW], NOW))
        self.assertFalse(states.working("Oxidized", [LONG_AGO, NOW + timedelta(hours=1)], NOW))
        self.assertFalse(states.working("Netdisco", [], NOW))

    def test_netdisco_tries_a_failed_switch_again_before_its_silence_counts(self):
        said = yaml.safe_load(
            (ROOT / "deploy/compose/netdisco/deployment.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(said["workers"], {"tasks": 16, "retry_after": "1 hour"})
        self.assertGreater(states.ROUND["Netdisco"], timedelta(hours=1))

    def test_a_time_ahead_of_the_clock_proves_nothing(self):
        self.assertEqual(self.after(NOW + timedelta(hours=1), LATELY), "partial")
        self.assertEqual(self.after(NOW + timedelta(seconds=5), LATELY), "netops_ready")

    def test_netbox_offers_exactly_these_states(self):
        class Loader(yaml.SafeLoader):
            pass

        Loader.add_constructor("!unsafe", Loader.construct_yaml_str)
        text = (ROOT / "gitops/netbox/custom-fields.yml").read_text(encoding="utf-8")
        said = yaml.load(text, Loader)
        (choices,) = (
            each["extra_choices"]
            for each in said["custom_field_choice_sets"]
            if each["name"] == "NetOps - state"
        )
        self.assertEqual(tuple(name for name, _ in choices), states.STATES)

    def test_no_job_takes_a_state_for_a_permission(self):
        """docs/constitution.md: an observation never grants access. A push asks for the merged baseline."""
        for folder in ("apps", "automation", "tools"):
            for path in (ROOT / folder).rglob("*"):
                if path.suffix in (".py", ".yml", ".sh") and "netops_state" in path.read_text(
                    encoding="utf-8"
                ):
                    self.assertEqual(path.name, "upkeep.py")  # what the health page leaves out
        for name in (
            "guard",
            "approval",
            "device_list",
            "preview",
            "proposals",
            "compliance",
            "semaphore",
        ):
            code = (ROOT / f"deploy/compose/netbox/netops_netbox/{name}.py").read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\bstates\.|netops_state", code), name)


if __name__ == "__main__":
    unittest.main()
