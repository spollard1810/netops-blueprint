"""Quality holds and the private per-transaction evidence of a converted batch."""

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

from test_api_mapping import DEFINITION, MARKER, ROW, SEEN, batch, step

from netops import api_mapping, api_quality

SECOND = {**ROW, "id": 2, "Caption": "synthetic-sw2", "IPAddress": "192.0.2.11"}


class Assess(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory())) / "device_inventory.json"

    def trust(self, *rows):
        """A prior snapshot, as a successful run leaves it."""
        text = json.dumps(api_mapping.convert(DEFINITION, [batch(*rows)])["records"])
        self.output.write_text(text, encoding="utf-8")
        return self.output.read_bytes()

    def assess(self, *rows, definition=DEFINITION, **options):
        result = api_mapping.convert(definition, [batch(*rows)])
        holds = api_quality.assess(result, definition, self.output, **options)
        return result, holds

    def evidence(self, result):
        directory = self.output.parent / "quality" / result["transaction_id"]
        return {path.name: json.loads(path.read_bytes()) for path in directory.iterdir()}

    def test_fewer_rows_than_the_snapshot_holds_the_batch_and_keeps_both(self):
        before = self.trust(ROW, SECOND)
        result, holds = self.assess(ROW)
        self.assertEqual(holds, ["count_drop"])
        self.assertEqual(self.output.read_bytes(), before)
        evidence = self.evidence(result)
        self.assertEqual(evidence["records.json"], result["records"])
        self.assertEqual(
            evidence["receipt.json"]["counts"],
            {"records": 1, "rejected_rows": 0, "prior_records": 2, "missing_ids": 1},
        )

    def test_an_empty_answer_is_a_drop_never_a_deletion(self):
        before = self.trust(ROW)
        self.assertEqual(self.assess()[1], ["count_drop"])
        self.assertEqual(self.output.read_bytes(), before)

    def test_as_many_other_records_hold_only_for_a_source_with_stable_ids(self):
        def rows(*numbers):
            return [{**ROW, "id": number, "Caption": f"synthetic-sw{number}"} for number in numbers]

        before = self.trust(*rows(*range(20)))
        for name, answer, missing, holds in (
            ("all are other ones", rows(*range(100, 120)), 20, ["ids_missing"]),
            ("a tenth, and new ones hide it", rows(*range(2, 25)), 2, ["ids_missing"]),
            ("one was replaced", rows(*range(1, 21)), 1, []),
            ("only more", rows(*range(30)), 0, []),
            ("fewer", rows(*range(10)), 10, ["count_drop", "ids_missing"]),
        ):
            with self.subTest(name):
                result, found = self.assess(*answer, stable_ids=True)
                self.assertEqual(found, holds)
                self.assertEqual("records.json" in self.evidence(result), bool(holds))
                counts = self.evidence(result)["receipt.json"]["counts"]
                self.assertEqual(counts["missing_ids"], missing)
                # Another source loses and gains records every day: for it only the number counts.
                self.assertEqual(
                    self.assess(*answer)[1], [hold for hold in holds if hold == "count_drop"]
                )
        self.assertEqual(self.output.read_bytes(), before)

    def test_a_rejected_row_may_be_one_of_the_missing_ids(self):
        self.trust(ROW, SECOND)
        bad = [{**row, "IPAddress": MARKER} for row in (ROW, SECOND)]
        result, holds = self.assess(*bad, stable_ids=True)
        self.assertEqual(holds, [])
        self.assertEqual(self.evidence(result)["receipt.json"]["counts"]["missing_ids"], 0)

    def test_no_prior_and_no_fewer_rows_hold_nothing(self):
        self.assertEqual(self.assess(ROW)[1], [])
        self.trust(ROW)
        for rows in ((ROW,), (ROW, SECOND)):
            with self.subTest(rows=len(rows)):
                result, holds = self.assess(*rows)
                self.assertEqual(holds, [])
                self.assertNotIn("records.json", self.evidence(result))

    def test_rejected_rows_are_quarantined_without_values_and_valid_work_is_kept(self):
        before = self.trust(ROW, SECOND)
        bad = {**SECOND, "IPAddress": MARKER, "password": MARKER}
        result, holds = self.assess(ROW, bad)
        self.assertEqual(holds, [])  # the source still answered two rows; the error holds the snapshot
        self.assertEqual(self.output.read_bytes(), before)
        evidence = self.evidence(result)
        self.assertEqual(
            evidence["quarantine.json"],
            [{"row": 2, "field": "IPAddress", "reason": "transform failed"}],
        )
        self.assertEqual([r["source"]["record_id"] for r in evidence["records.json"]], ["1"])
        self.assertNotIn(MARKER, json.dumps(evidence))

    def test_provenance_names_the_origin_of_every_field_and_keeps_the_source_time(self):
        definition = copy.deepcopy(DEFINITION)
        definition["mappings"][1]["transforms"] = [step("default", fallback="192.0.2.99")]
        without_address = {key: value for key, value in ROW.items() if key != "IPAddress"}
        result, _ = self.assess(without_address, definition=definition)
        (entry,) = self.evidence(result)["provenance.json"]
        self.assertEqual(entry["record_id"], "1")
        self.assertEqual(entry["observation"], {"timestamp": SEEN})
        self.assertEqual(entry["collected_at"], result["records"][0]["collected_at"])
        self.assertEqual(
            {pointer: (f["source_field"], f["value_from"]) for pointer, f in entry["fields"].items()},
            {
                "/device/name": ("Caption", "source"),
                "/device/management_ip": ("IPAddress", "transform"),
                "/site/name": ("Site.Name", "override_default"),
                "/observation/timestamp": ("ObservedAt", "source"),
            },
        )

    def test_the_evidence_of_a_transaction_is_never_overwritten(self):
        result, _ = self.assess(ROW)
        first = self.evidence(result)
        repeat = api_mapping.convert(
            DEFINITION, [batch(SECOND)], transaction_id=result["transaction_id"]
        )
        with self.assertRaisesRegex(ValueError, "could not be written"):
            api_quality.assess(repeat, DEFINITION, self.output)
        self.assertEqual(self.evidence(result), first)
        kept = [path.name for path in (self.output.parent / "quality").iterdir()]
        self.assertEqual(kept, [result["transaction_id"]])

    def test_an_invalid_or_foreign_transaction_id_writes_nothing(self):
        good = api_mapping.convert(DEFINITION, [batch(ROW)])
        foreign = copy.deepcopy(good)
        foreign["records"][0]["transaction_id"] = "0f8fad5b-d9cb-469f-a165-70867728950e"
        for name, result in {
            "path": good | {"transaction_id": "../escape"},
            "foreign": foreign,
        }.items():
            with self.subTest(name), self.assertRaises(ValueError):
                api_quality.assess(result, DEFINITION, self.output)
        self.assertEqual(list(self.output.parent.iterdir()), [])

    def test_an_unreadable_snapshot_is_not_taken_as_empty(self):
        for name, text in {"truncated": "[{", "not a list": "{}", "no records": "[{}]"}.items():
            self.output.write_text(text, encoding="utf-8")
            result = api_mapping.convert(DEFINITION, [batch(ROW)])
            with self.subTest(name), self.assertRaisesRegex(ValueError, "prior snapshot"):
                api_quality.assess(result, DEFINITION, self.output)
            self.assertEqual(self.output.read_text(encoding="utf-8"), text)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_evidence_is_readable_by_its_owner_only(self):
        result, _ = self.assess(ROW)
        directory = self.output.parent / "quality" / result["transaction_id"]
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        for path in directory.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)


if __name__ == "__main__":
    unittest.main()
