"""The webhooks to Node-RED inside a throwaway NetBox: `manage.py shell < lab/events_check.py` (lab/netbox_checks.sh)."""

import json
import logging
import os
import threading
import time
from datetime import timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from django.utils import timezone
from extras.models import CustomField
from netops_netbox import events
from netops_netbox.sync import apply

from connectors.netdisco import connector

if Device.objects.exists():
    raise SystemExit("not an empty NetBox; refusing")


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok", label)


GOT, ANSWERS, FOLLOWED, LOGGED = [], [], [], []
TOKEN = "flows-marker-41ab"


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        login = self.headers["Authorization"]
        GOT.append(body | {"token": login})
        status = ANSWERS.pop(0) if ANSWERS else 202
        # A failing server that sends back what it got, in the status line and in the body.
        self.send_response(status, login if status >= 300 else None)
        if status == 302:
            self.send_header("Location", "/elsewhere")
        self.end_headers()
        if status >= 300:
            self.wfile.write(login.encode())

    def do_GET(self):
        FOLLOWED.append(self.path)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_):
        pass


class Keep(logging.Handler):
    def emit(self, record):
        LOGGED.append(self.format(record))


logging.getLogger("netops.events").addHandler(Keep())
server = HTTPServer(("127.0.0.1", 0), Hook)
threading.Thread(target=server.serve_forever, daemon=True).start()
os.environ |= {
    "FLOWS_URL": f"http://127.0.0.1:{server.server_port}/hook/endpoint",
    "FLOWS_TOKEN": TOKEN,
}
events.SETTINGS = "/src/examples/onboarding.yml"

field = CustomField.objects.create(name="cam_mac", type="text")
field.object_types.set([field.object_types.model.objects.get(app_label="dcim", model="device")])
base = {
    "site": Site.objects.create(name="Harbor", slug="harbor"),
    "role": DeviceRole.objects.create(name="Access", slug="access"),
    "device_type": DeviceType.objects.create(
        manufacturer=Manufacturer.objects.create(name="Acme", slug="acme"), model="S1", slug="s1"
    ),
}
sw1 = Device.objects.create(name="sw1", **base)
for name, text in {
    "Gi1": "CAM",
    "Gi2": "door, ask Ana",
    "Gi3": "",
    "Gi4": "",
    "Gi5": "DEV: old",
    "Up1": "",
}.items():
    Interface.objects.create(device=sw1, name=name, type="1000base-t")
    Interface.objects.filter(name=name).update(
        description=text
    )  # past the guard: only a branch may do this
CAM, PC, PHONE = "00:40:8c:00:00:01", "00:50:56:00:00:02", "00:50:56:00:00:03"
Device.objects.create(name="lobby-east", custom_field_data={"cam_mac": CAM}, **base)
start = timezone.now()


def run(*places, minutes, neighbors=()):
    GOT.clear()
    rows = [
        {
            "mac": mac,
            "switch": "sw1",
            "port": port,
            "vlan": 10,
            "seen": start,
            "hostname": f"{mac[-2:]}.example.net",
        }
        for mac, port in places
    ]
    with (
        patch.object(events, "_neighbors", return_value=list(neighbors)),
        patch("django.db.transaction.on_commit", lambda work: work()),
    ):
        apply(rows, polled={"sw1"}, now=start + timedelta(minutes=minutes), tell=events.endpoints)
    return {(m["event"], m["mac"]): m for m in GOT}


expect("the first run tells nobody: everything is new", run((PC, "Gi3"), minutes=0), {})
said = run((PC, "Gi3"), (CAM, "Gi1"), minutes=3)
expect("only what is new is told", list(said), [("new", CAM)])
message = said["new", CAM]
expect("with the token", message.pop("token"), f"Bearer {TOKEN}")
expect(
    "where it is, what it is and a better description",
    message,
    {
        "event": "new", "mac": CAM, "name": "lobby-east", "kind": "camera", "category": "", "switch": "sw1", "port": "Gi1",
        "vlan": 10, "ip": "", "previous": None, "description": "CAM", "suggestion": "CAM: lobby-east",
    },
)  # fmt: skip
said = run((PC, "Gi3"), (CAM, "Gi2"), minutes=6)
expect(
    "a move tells from where, and keeps what a person wrote",
    [said["moved", CAM][key] for key in ("previous", "description", "suggestion")],
    [{"switch": "sw1", "port": "Gi1"}, "door, ask Ana", None],
)
said = run((PC, "Gi3"), (CAM, "Gi3"), minutes=9)
expect("two on one port are inferred, not a move a flow may act on", said, {})
said = run((PC, "Gi5"), (CAM, "Gi4"), minutes=12, neighbors=[("sw1", "Gi4", "AP: ", "ap-1", "")])
expect("nor does one behind an access point", said["moved", CAM]["suggestion"], None)
expect("a description with a mark stays: people write those too", said["moved", PC]["suggestion"], None)
said = run((CAM, "Gi4"), minutes=15)
expect("one that is gone is told, without a suggestion", said["missing", PC]["suggestion"], None)

links = [("sw1", "Up1", "SW: ", "core-1.example.net", "Ethernet3"), ("sw1", "Gi2", "AP: ", "ap-2", "")]
ask = partial(patch.object, events, "_neighbors", return_value=links)
GOT.clear()
with ask():
    events.neighbors()
    events.neighbors()
expect("a link names its port, once a day", [m["suggestion"] for m in GOT], ["SW: core-1 Ethernet3"])

aliases = [{"alias": "10.0.0.9", "address": "10.0.0.2"}]
switches = [{"address": "10.0.0.1"}, {"address": "10.0.0.2"}]
points = [{"switch": "10.0.0.1", "port": "Gi7", "name": "ap-7"}]
found = {"address": "10.0.0.1", "remote_port": "E1", "remote_name": "x"}
rows = [found | {"port": "Up1", "remote": "10.0.0.9"}, found | {"port": "Gi8", "remote": "10.9.9.9"}]
answers = {
    connector.ALIASES: aliases,
    connector.SWITCHES: switches,
    connector.ACCESS_POINTS: points,
    connector.LINKS: rows,
}
with patch.object(connector, "_query", side_effect=answers.get):
    expect(
        "neighbors are access points and switches Netdisco reads, nothing else",
        connector.neighbors(),
        [
            ("10.0.0.1", "Gi7", "AP: ", None, "ap-7", ""),
            ("10.0.0.1", "Up1", "SW: ", "10.0.0.2", "x", "E1"),
        ],
    )


def round_of(*links, answers=()):
    """One run of neighbors(); the names it sent, and what it logged."""
    GOT.clear()
    LOGGED.clear()
    ANSWERS[:] = answers
    with patch.object(
        events, "_neighbors", return_value=[("sw1", port, "AP: ", name, "") for port, name in links]
    ):
        events.neighbors()
    return [m["name"] for m in GOT], list(LOGGED)


Interface.objects.filter(name="Gi5").update(description="")
three = (("Gi3", "ap-3"), ("Gi4", "ap-4"), ("Gi5", "ap-5"))
with patch.object(events, "RETRY", 1):
    expect(
        "a run that fails half way says how far it got, once, without what came back",
        round_of(*three, answers=(202, 500)),
        (
            ["ap-3", "ap-4"],
            ["Node-RED failed (500): of 3 messages 1 delivered, 1 unknown, 1 not delivered"],
        ),
    )
expect("nothing is sent again at once", round_of(*three), ([], []))
time.sleep(2)
expect("later only what certainly never arrived, not what may have", round_of(*three), (["ap-5"], []))
with patch.object(events, "RETRY", 1):
    expect(
        "a redirect is a failure",
        round_of(("Gi3", "ap-6"), answers=(302,)),
        (["ap-6"], ["Node-RED failed (302): of 1 messages 0 delivered, 1 unknown, 0 not delivered"]),
    )
    expect("and is not followed", FOLLOWED, [])
    expect(
        "a refused login delivers nothing",
        round_of(("Gi4", "ap-7"), answers=(401,)),
        (["ap-7"], ["Node-RED failed (401): of 1 messages 0 delivered, 0 unknown, 1 not delivered"]),
    )
time.sleep(2)
expect("so it is due again", round_of(("Gi4", "ap-7")), (["ap-7"], []))

server.shutdown()
server.server_close()
GOT.clear()
LOGGED.clear()
run((CAM, "Gi1"), minutes=18)
expect("a Node-RED that is down does not stop the sync", GOT, [])
expect(
    "and the lost message is counted",
    LOGGED,
    ["Node-RED failed (URLError): of 1 messages 0 delivered, 0 unknown, 1 not delivered"],
)
print("EVENTS PASSED")
