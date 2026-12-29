import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from lab.https import server
from netops import api_runtime

DEFINITION = {
    "id": "device_inventory",
    "version": "1.0.0",
    "profile": "inventory_read",
    "operation": {"method": "GET", "path": "/devices"},
}
PROFILE = {"id": "inventory_read", "owner": "network", "url": "https://inventory.example.invalid"}
SECRET = "synthetic-webhook-signature-91c4"
ROOT = Path(__file__).resolve().parents[1]
LINE = json.loads((ROOT / "examples/api/trace.schema.json").read_text(encoding="utf-8"))


@unittest.skipUnless(os.name == "posix", "the runner locks files with flock")
class Runtime(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.chdir(ROOT))  # the canonical schema is read from the checkout
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "netops-api"
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("NETOPS_API_ALERT_URL", None)

    def run_of(self, definition=DEFINITION, profile=PROFILE, **options):
        return api_runtime.Run(self.directory, definition, profile, **options)

    def suspended(self):
        with self.run_of() as run:
            run.event("authentication", "rejected", code="auth_denied", status=401)
            run.suspend("auth_denied", stage="authentication")
        return run.transaction_id

    def events(self, transaction_id):
        """The lines of a trace, each of them as its contract says."""
        events = api_runtime.trace(self.directory, transaction_id)
        for event in events:
            Draft202012Validator(LINE).validate(event)
        return events

    def test_the_contract_of_a_line_has_the_words_the_runner_writes(self):
        Draft202012Validator.check_schema(LINE)
        words = {name: set(LINE["properties"][name]["enum"]) for name in ("stage", "outcome", "code")}
        self.assertEqual(
            words,
            {"stage": api_runtime.STAGES, "outcome": api_runtime.OUTCOMES, "code": api_runtime.CODES},
        )
        self.assertEqual(LINE["properties"]["schema_version"]["const"], api_runtime.TRACE_VERSION)

    def test_a_trace_from_before_the_contract_is_still_read_and_continued(self):
        with self.run_of() as run:
            run.event("output")
        path = self.directory / "traces" / f"{run.transaction_id}.jsonl"
        line = json.loads(path.read_text(encoding="utf-8"))
        del line["schema_version"]
        path.write_text(json.dumps(line) + "\n", encoding="utf-8")
        with self.run_of(transaction_id=run.transaction_id) as again:
            again.event("receipt")
        stages = [event["stage"] for event in api_runtime.trace(self.directory, run.transaction_id)]
        self.assertEqual(stages, ["output", "receipt"])

    def test_the_first_line_says_which_run_it_was_and_who_started_it(self):
        for options, started in (
            ({"task": "42", "by": "alice@example.invalid"}, (42, "alice@example.invalid")),
            ({"task": "43", "by": ""}, (43, None)),  # a schedule
            ({}, (None, None)),
        ):
            with self.subTest(options=options):
                with self.run_of(**options) as run:
                    run.event("ingress")
                    run.event("collection")
                first, second = self.events(run.transaction_id)
                self.assertEqual((first.get("task"), first.get("by")), started)
                self.assertFalse({"task", "by"} & second.keys())
        refused = self.run_of(task="45", by="carol")
        with self.run_of(), self.assertRaisesRegex(ValueError, "in progress"), refused:
            self.fail("two runs of one profile")
        (event,) = self.events(refused.transaction_id)
        self.assertEqual((event["code"], event["task"], event["by"]), ("run_busy", 45, "carol"))
        for options in ({"task": "4 2"}, {"task": "-1"}, {"by": "a\nb"}, {"by": "x" * 256}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.run_of(**options)

    def test_two_runs_keep_separate_private_traces(self):
        transactions = []
        for count in (1, 2):
            with self.run_of() as run:
                run.event("collection", count=count)
            transactions.append(run.transaction_id)
        self.assertNotEqual(*transactions)
        for count, transaction in enumerate(transactions, 1):
            self.assertEqual(str(uuid.UUID(transaction)), transaction)
            (event,) = self.events(transaction)
            self.assertEqual((event["stage"], event["count"]), ("collection", count))
            path = self.directory / "traces" / f"{transaction}.jsonl"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_a_second_run_of_a_busy_profile_is_refused_and_another_profile_runs(self):
        other = PROFILE | {"id": "camera_read"}
        with self.run_of():
            second = self.run_of()
            with self.assertRaisesRegex(ValueError, "in progress"), second:
                self.fail("two runs of one profile")
            with self.run_of(DEFINITION | {"profile": "camera_read"}, other):
                pass
        (refusal,) = self.events(second.transaction_id)
        self.assertEqual((refusal["outcome"], refusal["code"]), ("rejected", "run_busy"))
        with self.run_of():
            pass

    def test_a_hold_outlives_a_failed_alert_and_only_its_transaction_resumes_it(self):
        transaction = self.suspended()
        alert = self.events(transaction)[-1]
        self.assertEqual(
            (alert["destination"], alert["outcome"], alert["code"]),
            ("owner_alert", "failed", "alert_unconfigured"),
        )
        self.assertEqual(api_runtime.held(self.directory, "inventory_read"), "auth_denied")
        blocked = self.run_of()
        with self.assertRaisesRegex(ValueError, "suspended"), blocked:
            self.fail("a suspended profile ran")
        self.assertEqual(self.events(blocked.transaction_id)[0]["code"], "auth_denied")

        for wrong in (blocked.transaction_id, str(uuid.uuid4())):
            with self.assertRaisesRegex(ValueError, "another transaction"):
                api_runtime.resume(self.directory, "inventory_read", wrong, by="Carol Jones")
        for nobody in ("", " ", "Carol\nJones", "x" * 256, None):
            with self.assertRaisesRegex(ValueError, "name of a person"):
                api_runtime.resume(self.directory, "inventory_read", transaction, by=nobody)
        self.assertEqual(api_runtime.held(self.directory, "inventory_read"), "auth_denied")

        api_runtime.resume(self.directory, "inventory_read", transaction, by="Carol Jones")
        self.assertIsNone(api_runtime.held(self.directory, "inventory_read"))
        released = self.events(transaction)[-1]
        self.assertEqual(
            (released["code"], released["by"], released["owner"]),
            ("hold_resumed", "Carol Jones", "network"),
        )
        with self.run_of():
            pass
        with self.assertRaisesRegex(ValueError, "not suspended"):
            api_runtime.resume(self.directory, "inventory_read", transaction, by="Carol Jones")

    def test_a_damaged_hold_still_holds(self):
        transaction = self.suspended()
        (self.directory / "holds" / "inventory_read.json").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "suspended"), self.run_of():
            self.fail("a damaged hold was ignored")
        with self.assertRaisesRegex(ValueError, "unreadable"):
            api_runtime.resume(self.directory, "inventory_read", transaction, by="Carol Jones")

    def test_an_unreachable_webhook_keeps_the_hold_and_its_address_stays_secret(self):
        # Port 1 has no listener.
        os.environ["NETOPS_API_ALERT_URL"] = f"https://127.0.0.1:1/hook?sig={SECRET}"
        transaction = self.suspended()
        self.assertEqual(self.events(transaction)[-1]["code"], "connection_failed")
        self.assertEqual(api_runtime.held(self.directory, "inventory_read"), "auth_denied")
        for path in self.directory.rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET.encode(), path.read_bytes(), path.name)

    def test_the_owner_alert_is_one_https_post_and_no_redirect_is_followed(self):
        requests, status = [], [202]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(status[0])
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        with server(Handler) as (url, certificate):
            os.environ["REQUESTS_CA_BUNDLE"] = certificate
            os.environ["NETOPS_API_ALERT_URL"] = f"{url.rstrip('/')}/hook?sig={SECRET}"
            transaction = self.suspended()
            self.assertEqual(self.events(transaction)[-1]["outcome"], "succeeded")
            ((path, body),) = requests
            self.assertEqual(path, f"/hook?sig={SECRET}")
            text = json.loads(body)["attachments"][0]["content"]["body"][0]["text"]
            for part in (
                "network",
                "inventory_read",
                "Stage: authentication.",
                "auth_denied",
                transaction,
            ):
                self.assertIn(part, text)

            api_runtime.resume(self.directory, "inventory_read", transaction, by="Carol Jones")
            requests.clear()
            status[0] = 307
            redirected = self.suspended()
            self.assertEqual(len(requests), 1)
            self.assertEqual(self.events(redirected)[-1]["code"], "http_error")
            self.assertEqual(api_runtime.held(self.directory, "inventory_read"), "auth_denied")

    def test_a_trace_takes_no_free_text(self):
        with self.run_of() as run:
            for event in (
                {"code": f"provider said {SECRET}"},
                {"entity": f"device {SECRET}"},
                {"destination": "https://inventory.example.invalid"},
                {"status": "401 Unauthorized"},
                {"outcome": SECRET + " failed"},
            ):
                with self.assertRaises(ValueError) as refused:
                    run.event("collection", **event)
                self.assertNotIn(SECRET, str(refused.exception))
            self.assertFalse((self.directory / "traces").exists())
            run.event("validation", record=f"Authorization: Bearer {SECRET}", entity="device")
            run.event("validation", record="SN-0042", entity="device")
        hashed, plain = self.events(run.transaction_id)
        self.assertRegex(hashed["record"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(plain["record"], "SN-0042")
        self.assertNotIn(SECRET, json.dumps(hashed))

    def test_only_the_same_definition_and_profile_reopen_a_trace(self):
        with self.run_of() as run:
            run.event("output", count=3)
            run.event("receipt")
        with self.run_of(transaction_id=run.transaction_id) as again:
            again.event("downstream_execution", destination="monitoring")
        events = self.events(run.transaction_id)
        self.assertEqual(
            [event["stage"] for event in events], ["output", "receipt", "downstream_execution"]
        )
        root = events[0]["span_id"]
        self.assertNotIn("parent_span_id", events[0])
        self.assertEqual([event["parent_span_id"] for event in events[1:]], [root, root])
        self.assertEqual(len({event["span_id"] for event in events}), 3)
        self.assertEqual({event["trace_id"] for event in events}, {uuid.UUID(run.transaction_id).hex})
        self.assertEqual({event["correlation_id"] for event in events}, {run.transaction_id})
        for definition, profile in (
            (DEFINITION | {"version": "1.0.1"}, PROFILE),
            (DEFINITION, PROFILE | {"owner": "facilities"}),
        ):
            with self.assertRaisesRegex(ValueError, "no matching trace"):
                self.run_of(definition, profile, transaction_id=run.transaction_id)
        for transaction in (str(uuid.uuid4()), "../holds/inventory_read", run.transaction_id.upper()):
            with self.assertRaises(ValueError):
                self.run_of(transaction_id=transaction)

    def test_record_events_of_one_batch_hang_below_the_first_span(self):
        with self.run_of() as run:
            run.records("validation", [("1", "device"), ("2", "device")])
            run.records("validation", [])
            run.event("output")
        events = self.events(run.transaction_id)
        self.assertEqual([event.get("record") for event in events], ["1", "2", None])
        root = events[0]["span_id"]
        self.assertEqual([event["parent_span_id"] for event in events[1:]], [root, root])

    def test_a_trace_whose_correlation_was_changed_is_not_continued(self):
        with self.run_of() as run:
            run.event("output")
        path = self.directory / "traces" / f"{run.transaction_id}.jsonl"
        event = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps(event | {"trace_id": uuid.uuid4().hex}) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no matching trace"):
            self.run_of(transaction_id=run.transaction_id)

    def test_the_command_line_searches_and_resumes(self):
        transaction = self.suspended()

        def command(*arguments):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = api_runtime.main([*arguments, "--directory", str(self.directory)])
            return status, output.getvalue()

        status, output = command("trace", transaction)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output.splitlines()[0])["status"], 401)
        by = ("--transaction", transaction, "--by", "Carol Jones")
        self.assertEqual(command("resume", "../traces", *by)[0], 1)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as said:
            command("resume", "inventory_read", "--transaction", transaction)
        self.assertIn("--by", said.getvalue())
        self.assertEqual(api_runtime.held(self.directory, "inventory_read"), "auth_denied")
        self.assertEqual(command("resume", "inventory_read", *by)[0], 0)
        self.assertIsNone(api_runtime.held(self.directory, "inventory_read"))


if __name__ == "__main__":
    unittest.main()
