"""Ephemeral SWIS contract lab. No access to a real SolarWinds server or devices."""

import base64
import json
import os
import re
import secrets
import ssl
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from lab.https import server

# The columns of a node this lab knows besides those its nodes have; a query for any other is refused, as SWIS does.
COLUMNS = (
    *("NodeID", "Caption", "SysName", "DNS", "IPAddress", "MachineType", "Vendor", "Location"),
    *("EngineID", "ObjectSubType", "SNMPVersion"),
)
SELECT = re.compile(
    r"SELECT (?:TOP (?P<top>\d+) )?(?P<columns>.+?) FROM (?P<entity>Orion\.\w+)(?: (?P<alias>[A-Z]))?"
    r"(?: WHERE (?P<where>.+?))?(?: ORDER BY (?P<order>\S+))?"
)
CONDITION = re.compile(r"(\S+?) ?([=>]) ?(?:@(\w+)|'([^']*)')")


class Orion:
    """Answers the SWQL this repository sends as SWIS does: only the columns a query selects, a refusal for one that does not
    exist, at most TOP rows, and in no promised order without ORDER BY."""

    def __init__(self):
        self.nodes = json.loads(
            (Path(__file__).resolve().parents[1] / "connectors/solarwinds/sample.json").read_text()
        )
        self.settings = []
        self.pollers = []
        self.fail_on = None

    def rows(self, entity):
        """(the columns of an entity, its rows)"""
        if entity == "Orion.Nodes":
            custom = {name for node in self.nodes for name in node.get("custom", {})}
            nodes = [
                {name: value for name, value in node.items() if name not in ("custom", "groups")}
                | {f"CustomProperties.{name}": node.get("custom", {}).get(name) for name in custom}
                for node in self.nodes
            ]
            return {*COLUMNS, *(name for node in nodes for name in node)}, nodes
        if entity == "Orion.CustomProperty":
            names = {name for node in self.nodes for name in node.get("custom", {})}
            found = [{"Table": "NodesCustomProperties", "Field": name} for name in names]
            return {"Table", "Field"}, found
        if entity == "Orion.ContainerMembers":
            keys = ("MemberEntityType", "MemberPrimaryID", "Container.Name")
            found = [
                dict(zip(keys, ("Orion.Nodes", node["NodeID"], group), strict=True))
                for node in self.nodes
                for group in node.get("groups", ())
            ]
            return set(keys), found
        return {
            "Orion.Engines": ({"EngineID"}, [{"EngineID": 1}]),
            "Orion.Credential": ({"ID"}, [{"ID": 7}]),
            "Orion.NodeSettings": ({"NodeID", "SettingName", "SettingValue"}, self.settings),
            "Orion.Pollers": ({"NetObject", "PollerType", "Enabled"}, self.pollers),
        }[entity]

    def query(self, sql, given):
        asked = SELECT.fullmatch(sql)
        if not asked:
            raise ValueError("unsupported query")
        columns, rows = self.rows(asked["entity"])

        def column(text):
            name = text.removeprefix(f"{asked['alias']}.") if asked["alias"] else text
            if name not in columns:
                raise ValueError(f"no column {name}")
            return name

        def holds(row, condition):
            name, sign, parameter, text = CONDITION.fullmatch(condition).groups()
            value, wanted = row.get(column(name)), given[parameter] if parameter else text
            if sign == ">":
                return value > wanted
            # Orion's database compares text without regard to case.
            return str(value).lower() == str(wanted).lower()

        if asked["where"]:
            ways = [way.split(" AND ") for way in asked["where"].split(" OR ")]
            rows = [row for row in rows if any(all(holds(row, one) for one in way) for way in ways)]
        if count := re.fullmatch(r"COUNT\((\w+)\) AS (\w+)", asked["columns"]):
            column(count[1])
            return [{count[2]: len(rows)}]
        if asked["order"]:
            rows = sorted(rows, key=lambda row: row[column(asked["order"])])
        else:
            rows = rows[::-1]
        wanted = {}
        for text in asked["columns"].split(", "):
            path, _, alias = text.partition(" AS ")
            wanted[alias or path.rpartition(".")[2]] = column(path)
        return [
            {shown: row.get(name) for shown, name in wanted.items()}
            for row in rows[: int(asked["top"] or len(rows))]
        ]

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


def handler(state, accepted):
    """Request handler for one Orion; `accepted` are the Authorization header values that may use it."""
    prefix = "/SolarWinds/InformationService/v3/Json/"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            # Read first: closing on unread data resets the connection, and the answer can be lost.
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.headers.get("Authorization") not in accepted:
                return self.send_error(401)
            if not self.path.startswith(prefix):
                return self.send_error(404)
            action = self.path[len(prefix) :]
            if state.fail_on == action:
                return self.send_error(503)
            try:
                payload = json.loads(body)
                if action == "Query":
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
def simulator():
    state = Orion()
    password = secrets.token_urlsafe(24)
    key_value = secrets.token_urlsafe(24)
    state.key = key_value
    accepted = (
        "Basic " + base64.b64encode(f"lab:{password}".encode()).decode(),
        "Bearer " + key_value,
    )
    with server(handler(state, accepted), "127.0.0.1", 0) as (url, certificate):
        yield (
            state,
            {
                "SWIS_URL": url,
                "SWIS_USER": "lab",
                "SWIS_PASSWORD": password,
                "REQUESTS_CA_BUNDLE": certificate,
                "NO_PROXY": "127.0.0.1",
            },
        )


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
    listener = HTTPServer(("0.0.0.0", 17774), handler(Live(), accepted))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    listener.socket = context.wrap_socket(listener.socket, server_side=True)
    listener.serve_forever()


if __name__ == "__main__":
    main()
