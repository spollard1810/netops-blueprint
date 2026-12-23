"""Ephemeral SWIS contract lab. No access to a real SolarWinds server or devices."""

import base64
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class Orion:
    def __init__(self):
        self.nodes = json.loads(
            (Path(__file__).resolve().parents[1] / "connectors/solarwinds/sample.json").read_text()
        )
        self.settings = []
        self.pollers = []
        self.fail_on = None

    def query(self, sql, p):
        if "FROM Orion.Engines " in sql:
            return [{"EngineID": 1}] if p["engine"] == 1 else []
        if "FROM Orion.Credential " in sql:
            return [{"ID": 7}] if p["credential"] == 7 else []
        if "FROM Orion.NodeSettings " in sql:
            return [
                s for s in self.settings if s["NodeID"] == p["id"] and s["SettingName"] == p["setting"]
            ]
        if "FROM Orion.Pollers " in sql:
            return [r for r in self.pollers if r["NetObject"] == p["target"]]
        if "FROM Orion.CustomProperty " in sql:
            return [
                {"Field": name}
                for name in {name for node in self.nodes for name in node.get("custom", {})}
            ]
        if "FROM Orion.Nodes" not in sql:
            raise ValueError("unsupported query")
        if "COUNT(NodeID)" in sql:
            return [{"Total": len(self.nodes)}]
        if "NodeID > @cursor" in sql:
            custom = re.findall(r"N\.CustomProperties\.(\w+) AS (\w+)", sql)
            return [
                {k: v for k, v in n.items() if k != "custom"}
                | {alias: n.get("custom", {}).get(name) for name, alias in custom}
                for n in self.nodes
                if n["NodeID"] > p["cursor"]
            ][:500]
        if "NodeID IN (" in sql:
            return [n for n in self.nodes if n["NodeID"] in p.values()]
        if "IPAddress=@ip OR Caption=@caption OR NodeID=@id" in sql:
            return [
                n
                for n in self.nodes
                if n["IPAddress"] == p["ip"]
                or n["Caption"].lower() == p["caption"].lower()
                or n["NodeID"] == p["id"]
            ]
        raise ValueError("unsupported predicate")

    def create(self, entity, data):
        if entity == "Orion.Nodes":
            number = max(n["NodeID"] for n in self.nodes) + 1
            if any(n["IPAddress"] == data["IPAddress"] for n in self.nodes):
                raise ValueError("duplicate")
            self.nodes.append(dict(data, NodeID=number, MachineType="Simulated"))
            return f"swis://lab/Orion/Orion.Nodes/NodeID={number}"
        if entity == "Orion.NodeSettings" and data["SettingName"] == "ROSNMPCredentialID":
            self.settings.append(data)
            return f"swis://lab/Orion/Orion.NodeSettings/NodeSettingID={len(self.settings)}"
        if entity == "Orion.Pollers" and data["NetObject"] == f"N:{data['NetObjectID']}":
            self.pollers.append(data)
            return f"swis://lab/Orion/Orion.Pollers/PollerID={len(self.pollers)}"
        raise ValueError("unsupported entity")


def handler(state, accepted, monitoring=None):
    """Request handler for one Orion; `accepted` are the Authorization header values that may use it."""
    prefix = "/SolarWinds/InformationService/v3/Json/"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.headers.get("Authorization") not in accepted:
                return self.send_error(401)
            if not self.path.startswith(prefix):
                return self.send_error(404)
            action = self.path[len(prefix) :]
            if state.fail_on == action:
                return self.send_error(503)
            try:
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if monitoring is not None and action.startswith("Lab/"):
                    value = monitoring.dispatch(action[4:], payload)
                elif action == "Query":
                    value = {"results": state.query(payload["query"], payload["parameters"])}
                elif action.startswith("Create/"):
                    value = state.create(action[7:], payload)
                else:
                    return self.send_error(404)
            except (KeyError, TypeError, ValueError):
                return self.send_error(400)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *args):
            # No request bodies or access logs in CI.
            return

    return Handler


@contextmanager
def simulator(*, monitoring=None, appliance=False):
    if appliance and not Path("/srv/netops/state/disposable-vm").exists():
        raise ValueError("guest-only simulator requires disposable marker")
    host, port = ("10.42.0.1", 19443) if appliance else ("127.0.0.1", 0)
    state = Orion()
    password = secrets.token_urlsafe(24)
    key_value = secrets.token_urlsafe(24)
    state.key = key_value
    accepted = (
        "Basic " + base64.b64encode(f"lab:{password}".encode()).decode(),
        "Bearer " + key_value,
    )
    with (
        tempfile.TemporaryDirectory() as temp,
        HTTPServer((host, port), handler(state, accepted, monitoring)) as server,
    ):
        cert = Path(temp) / "lab.pem"
        key = Path(temp) / "lab.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                f"subjectAltName=IP:{host}",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield (
                state,
                {
                    "SWIS_URL": f"https://{host}:{server.server_port}",
                    "SWIS_USER": "lab",
                    "SWIS_PASSWORD": password,
                    "REQUESTS_CA_BUNDLE": str(cert),
                    "NO_PROXY": "127.0.0.1",
                },
            )
        finally:
            server.shutdown()
            worker.join()


def main():
    """Serve a node list until stopped (lab/onboard_live.sh): python -m lab.swis NODES.json CERT KEY

    The login is the environment's SWIS_USER and SWIS_PASSWORD. The node list is read again for every request.
    """
    nodes, cert, key = map(Path, sys.argv[1:])
    login = f"{os.environ['SWIS_USER']}:{os.environ['SWIS_PASSWORD']}"

    class Live(Orion):
        def query(self, sql, p):
            self.nodes = json.loads(nodes.read_text())
            return super().query(sql, p)

    accepted = ("Basic " + base64.b64encode(login.encode()).decode(),)
    server = HTTPServer(("0.0.0.0", 17774), handler(Live(), accepted))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
