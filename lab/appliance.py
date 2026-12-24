"""Local HTTPS fixtures for a fresh, isolated appliance only. No live vendor addresses."""

import base64
import json
import secrets
import ssl
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from lab.swis import Orion


@contextmanager
def fixtures(cert, key):
    state = Orion()
    state.calls = []
    state.reject = None
    auth = secrets.token_hex(20)
    basic = "Basic " + base64.b64encode(f"test:{auth}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            state.calls.append(parsed.path)
            if parsed.path == state.reject:
                return self.send_error(503)
            if self.headers.get("Authorization") != "Bearer " + auth:
                return self.send_error(401)
            if parsed.path == "/api/endpoint":
                query = parse_qs(parsed.query)
                first = int(query["offset"][0]) + 1
                last = min(3, first + int(query["limit"][0]) - 1)
                return self.send(
                    {
                        "count": 3,
                        "_embedded": {
                            "items": [
                                {
                                    "id": i,
                                    "mac_address": f"0200000000{i:02x}",
                                    "status": "Known",
                                    "attributes": {"ignore": "private"},
                                }
                                for i in range(first, last + 1)
                            ]
                        },
                    }
                )
            if parsed.path == "/axis-cgi/externalipdeviceinfo/list.cgi":
                return self.send(
                    b"<Response><ListDevicesSuccess><Device><Id>8</Id><Description>Dock</Description><Address>192.0.2.161</Address><Serialnumber>DEMO0008</Serialnumber></Device></ListDevicesSuccess></Response>"
                )
            self.send_error(404)

        def do_POST(self):
            state.calls.append(self.path)
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/oauth" and data == {
                "client_id": "demo",
                "client_secret": auth,
                "grant_type": "client_credentials",
            }:
                return self.send({"access_token": auth})
            if (
                self.path == "/SolarWinds/InformationService/v3/Json/Query"
                and self.headers.get("Authorization") == basic
            ):
                return self.send({"results": state.query(data["query"], data["parameters"])})
            self.send_error(401)

        def send(self, data):
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield state, f"https://127.0.0.1:{server.server_port}", auth
        finally:
            server.shutdown()
            worker.join()


def exercise():
    """On a disposable installed host: three HTTPS feeds through `netopsctl configure`, failure retention, timer.

    Needs an OpenBao token allowed to write `<mount>/<collector>/*` in BAO_TOKEN (e.g. the editor policy).
    """
    import os
    import subprocess
    import tempfile
    from pathlib import Path

    from tools import credentials, identity, synchronize
    from tools.identity import STATE

    if not (STATE / "disposable-vm").exists():
        raise RuntimeError("requires a disposable VM marker")
    cfg = synchronize.configuration()
    if cfg["sources"]:
        raise ValueError("refuse existing sources")
    doc = credentials.load()
    token = os.environ["BAO_TOKEN"]
    with tempfile.TemporaryDirectory() as work:
        cert, key = Path(work) / "server.crt", Path(work) / "server.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
        )
        with fixtures(cert, key) as (server, url, secret):
            for name, kind, values in [
                ("monitor", "solarwinds", {"username": "test", "password": secret}),
                ("nac", "clearpass", {"client_id": "demo", "client_secret": secret}),
                ("west", "axis", {"key": secret}),
            ]:
                identity.bao(f"{doc['mount']}/data/{doc['collector']}/{name}", {"data": values}, token)
                cfg["sources"][name] = {
                    "kind": kind,
                    "url": url,
                    "enabled": True,
                    "ca_file": str(cert.resolve()),
                }
            identity.save(STATE / "test-config.json", cfg)
            subprocess.run(["netopsctl", "configure", str(STATE / "test-config.json")], check=True)

            def check():
                for name, count in [("monitor", 13), ("nac", 3), ("west", 1)]:
                    payload = (synchronize.PUBLISHED / f"{name}.json").read_text()
                    assert (
                        secret not in payload
                        and "private" not in payload
                        and len(json.loads(payload)["records"]) == count
                    )

            check()
            old = (synchronize.PUBLISHED / "nac.json").read_bytes()
            server.reject = "/api/endpoint"
            result = subprocess.run(["netopsctl", "sync"])
            assert result.returncode and old == (synchronize.PUBLISHED / "nac.json").read_bytes()
            server.reject = None
            subprocess.run(["systemctl", "start", "netops-sync.service"], check=True)
            check()
            print(
                "PASS: all three HTTPS feeds, failed feed retention, independent recovery and timer service"
            )
            for row in cfg["sources"].values():
                row["enabled"] = False
            identity.save(STATE / "test-config.json", cfg)
            subprocess.run(["netopsctl", "configure", str(STATE / "test-config.json")], check=True)


if __name__ == "__main__":
    exercise()
