"""A small Arista CloudVision: the two calls connectors/cloudvision uses, answered the way the published examples show.

python -m lab.cloudvision HOST PORT TOKEN NAME=CONFIGURATION-FILE ...   serve these switches until stopped
"""

import json
import sys
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from lab.https import server

SAMPLE = Path(__file__).resolve().parents[1] / "connectors/cloudvision/sample.json"
TOKEN = "service-account-canary"


class Tenant:
    def __init__(self, token=TOKEN, devices=None, configurations=None):
        self.token = token
        self.devices = (
            devices if devices is not None else json.loads(SAMPLE.read_text(encoding="utf-8"))
        )
        self.configurations = configurations or {}  # by MAC address
        self.broken = False  # stop in the middle of the list


@contextmanager
def simulator(tenant, host="127.0.0.1", port=0):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if self.headers.get("Authorization") != f"Bearer {tenant.token}":
                return self.answer(401, '{"code": 16, "message": "unauthenticated"}')
            if url.path == "/api/resources/inventory/v1/Device/all":
                rows = [{"result": {"value": row, "type": "INITIAL"}} for row in tenant.devices]
                if tenant.broken:
                    rows[1:] = [{"error": {"code": 13, "message": "internal"}}]
                return self.answer(200, "\n".join(map(json.dumps, rows)) + "\n")
            if url.path == "/cvpservice/inventory/device/config":
                text = tenant.configurations.get(parse_qs(url.query)["netElementId"][0])
                found = (
                    {"output": text}
                    if text
                    else {"errorCode": "122401", "errorMessage": "secret-canary"}
                )
                return self.answer(200, json.dumps(found))
            self.answer(404, "{}")

        def answer(self, status, text):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *args):
            pass

    with server(Handler, host, port) as (url, certificate):
        yield url, certificate


if __name__ == "__main__":
    host, port, token, *switches = sys.argv[1:]
    devices, configurations = [], {}
    for number, item in enumerate(switches, 1):
        name, _, path = item.partition("=")
        mac = f"02:00:00:00:00:{number:02x}"
        devices.append(
            {
                "key": {"deviceId": f"LABCV{number:07}"},
                "softwareVersion": "4.23.2.1F",
                "modelName": "vEOS",
                "hostname": name,
                "systemMacAddress": mac,
                "streamingStatus": "STREAMING_STATUS_ACTIVE",
            }
        )
        configurations[mac] = Path(path).read_text(encoding="utf-8")
    with simulator(Tenant(token, devices, configurations), host, int(port)) as (url, certificate):
        print(url, flush=True)
        print(Path(certificate).read_text(), flush=True)
        while True:
            time.sleep(60)
