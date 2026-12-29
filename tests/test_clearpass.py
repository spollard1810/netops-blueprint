import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from connectors.clearpass import connector
from lab.clearpass import message

CAMERA = message("00408c000001", "Network Camera", "Axis Network Camera")
# The published sample (docs.trellix.com, ClearPass log format), byte for byte.
SAMPLE = (
    "<143>Aug 11 2016 14:59:50 172.20.21.100 CEF:0|Aruba Networks|ClearPass|6.6.1.84176|1009|Endpoints|1| "
    "dmac=784b877a4155 cs6=Murata Manufacturing Co., Ltd. cs6Label=Endpoint.MAC-Vendor dst=172.20.21.7 duser=bob "
    "cs3=Computer cs3Label=Endpoint.Device-Category cs4=Linux cs4Label=Endpoint.Device-Family cs5=Linux Computer "
    "cs5Label=Endpoint.Device-Name ArubaClearpassEndpointConflict=f ArubaClearpassEndpointStatus=Known "
    "deviceCustomDate1=Aug 03 2016 14:31:54 deviceCustomDate1Label=Endpoint.Added-At rt=Aug 11 2016 14:56:52 "
    "dvc=172.20.21.100 cat=Insight Logs"
)
GUEST = (
    "<143>Aug 10 2016 15:18:04 172.20.21.100 CEF:0|Aruba Networks|ClearPass|6.6.1.84176|2006|Guest Access|1| "
    "duser=bob dmac=784b877a4155 cat=Session Logs"
)


class ClearPass(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        patcher = patch.dict(os.environ, {"NETOPS_SYSLOG": folder.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fields = connector.load_mapping("none")

    def receive(self, *lines, name="clearpass", age=0):
        path = self.folder / name
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        os.utime(path, (1_800_000_000 - age,) * 2)

    def records(self):
        rows, _ = connector.read(self.fields)
        return {record["mac"]: record for record in connector.records(rows, self.fields)}

    def test_the_published_sample(self):
        row = connector.parse(SAMPLE)
        self.assertEqual(row["Endpoint.MAC-Vendor"], "Murata Manufacturing Co., Ltd.")
        self.assertEqual(row["Endpoint.Added-At"], "Aug 03 2016 14:31:54")
        self.receive(SAMPLE)
        self.assertEqual(
            self.records(),
            {
                "78:4b:87:7a:41:55": {
                    "mac": "78:4b:87:7a:41:55",
                    "category": "Computer",
                    "maker": "Murata Manufacturing Co., Ltd.",
                    "product": "Linux Computer",
                    "access": "Known",
                }
            },
        )

    def test_other_and_damaged_messages_are_left_out(self):
        cut = CAMERA[: CAMERA.index("dmac=") + 9]
        for line in (
            "",
            "CEF:",
            "CEF:0|a|b",
            GUEST,
            cut.replace("dmac=0040", "x"),
            "Endpoint.MAC-Address=1",
        ):
            self.assertIsNone(connector.parse(line), line)
        self.receive(GUEST, cut, CAMERA, "\x00\xff|||===")
        self.assertEqual(list(self.records()), ["00:40:8c:00:00:01"])

    def test_escaped_characters(self):
        row = connector.parse(message("00408c000001", r"A\=B", r"Say \\ or \= x", maker=r"Smith \| Co"))
        self.assertEqual(row["Endpoint.Device-Category"], "A=B")
        self.assertEqual(row["Endpoint.Device-Name"], "Say \\ or = x")
        self.assertEqual(row["Endpoint.MAC-Vendor"], "Smith | Co")

    def test_a_message_of_blanks_costs_no_time(self):
        """UDP hides who really sent it: a few long ones must not keep NetBox's worker busy for minutes."""
        long = CAMERA.replace("cs3=Network Camera", "cs3=Network" + " " * 60_000 + "Camera")
        started = time.perf_counter()
        self.assertIn("Endpoint.Status", connector.parse(long))
        self.assertLess(time.perf_counter() - started, 2)

    def test_the_latest_message_wins_across_files_but_never_erases(self):
        self.receive(message("00408c000001", "Unknown", "Thing"), name="clearpass.2026-12-23-1", age=60)
        self.receive(CAMERA, message("0040.8c00.0001", "", "", status="Disabled"))
        record = self.records()["00:40:8c:00:00:01"]
        self.assertEqual((record["category"], record["product"]), ("Camera", "Axis Network Camera"))
        self.assertEqual(record["access"], "Disabled")

    def test_nothing_and_the_wrong_format(self):
        self.assertEqual(connector.read(self.fields), ([], []))
        self.receive("Endpoint.MAC-Address=00408c000001,Endpoint.Status=Known")
        with self.assertRaisesRegex(ValueError, "1 messages arrived, but none .* CEF"):
            connector.read(self.fields)

    def test_a_column_nobody_selected_is_named(self):
        self.receive(CAMERA.replace(" cs3=Network Camera cs3Label=Endpoint.Device-Category", ""))
        self.assertEqual(connector.read(self.fields)[1], ["Endpoint.Device-Category"])


if __name__ == "__main__":
    unittest.main()
