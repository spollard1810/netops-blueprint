"""A small Prisma SD-WAN: the calls connectors/ion uses, with the real API's rules. No Palo Alto service is contacted.

Rules kept from the real one: a token comes from client ID, secret and tenant together; every call answers 403 until
`profile` was read with that token; a token expires (here on request).
"""

import base64
import json
import re
import secrets
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs

from lab.https import server

SAMPLE = Path(__file__).resolve().parents[1] / "connectors/ion/sample.json"
SITE, ROUTER = "16400000000000001", "16500000000000001"


class Tenant:
    client, secret, tsg = (
        "netops@1000000001.iam.panserviceaccount.com",
        secrets.token_urlsafe(16),
        "1000000001",
    )

    def __init__(self):
        rows = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.elements = [row["element"] for row in rows]
        self.sites = [row["site"] for row in rows if row["site"]]
        self.tokens = {}  # token -> profile was read
        self.partial = False
        port = {"admin_up": True, "mtu": 1500, "description": None, "ipv4_config": None}
        self.interfaces = [
            port
            | {
                "id": "1",
                "name": "1",
                "type": "port",
                "description": "ISP A",
                "ipv4_config": {"type": "dhcp"},
            },
            port
            | {
                "id": "2",
                "name": "2",
                "type": "port",
                "ipv4_config": {"type": "static", "static_config": {"address": "198.51.100.2/30"}},
            },
            port
            | {
                "id": "3",
                "name": "5.10",
                "type": "subinterface",
                "description": "Users",
                "ipv4_config": {"type": "static", "static_config": {"address": "10.20.10.1/24"}},
            },
            port | {"id": "4", "name": "4", "type": "port", "admin_up": False},
        ]
        self.wan = [
            {
                "id": "w1",
                "name": "ISP A fiber",
                "network_id": "n1",
                "type": "publicwan",
                "link_bw_down": 500,
                "link_bw_up": 50,
            },
            {
                "id": "w2",
                "name": "MPLS",
                "network_id": "n2",
                "type": "privatewan",
                "link_bw_down": 20.5,
                "link_bw_up": 20.5,
            },
        ]
        self.lan = [
            {
                "id": "l1",
                "name": "Users",
                "ipv4_config": {"prefixes": ["10.20.10.0/24"]},
                "ipv6_config": None,
            }
        ]
        self.peers = [
            {
                "id": "b1",
                "name": "core",
                "peer_ip": "10.20.10.2",
                "remote_as_num": "65001",
                "bgp_config": {"md5_secret": "BGP-CANARY"},
            }
        ]

    def get(self, path):
        site, router = f"/api/sites/{SITE}", f"/api/sites/{SITE}/elements/{ROUTER}"
        lists = {
            "/api/elements": self.elements,
            "/api/sites": self.sites,
            "/api/wannetworks": [{"id": "n1", "name": "ISP A"}, {"id": "n2", "name": "Carrier B"}],
            f"{site}/waninterfaces": self.wan,
            f"{site}/lannetworks": self.lan,
            f"{router}/interfaces": self.interfaces,
            f"{router}/bgppeers": self.peers,
            f"{router}/bgppeers/status": [{"id": "b1", "state": "Established", "uptime": "3d"}],
            **{
                f"{router}/{name}": []
                for name in ("staticroutes", "ospfconfigs", "snmpagents", "syslogservers")
            },
        }
        if path in lists:
            rows = lists[path]
            shown = rows[:-1] if self.partial and path == "/api/elements" else rows
            return {"count": len(rows), "items": shown, "_etag": secrets.randbelow(9)}
        if found := re.fullmatch(r"/api/elements/(\d+)", path):
            return next((e for e in self.elements if e["id"] == found[1]), None)
        if path == site:
            return self.sites[0]
        if path == f"{router}/interfaces/1/status":
            return {"ipv4_addresses": ["203.0.113.6/29"], "operational_state": "up"}
        return None

    def topology(self, body):
        if body["type"] != "basenet" or body["nodes"] != [SITE]:
            return {"nodes": [], "links": []}
        vpn = {"type": "public-anynet", "source_site_name": "Harbor", "target_site_name": "Datacenter"}
        return {
            "nodes": [{"id": SITE, "name": "Harbor"}],
            "links": [
                vpn | {"source_circuit_name": "ISP A fiber", "status": "up"},
                vpn | {"type": "private-anynet", "source_circuit_name": "MPLS", "status": "down"},
                {"type": "internet-stub", "status": "up"},
            ],
        }


@contextmanager
def simulator():
    """(tenant, environment for the connector)"""
    tenant = Tenant()
    expected = "Basic " + base64.b64encode(f"{tenant.client}:{tenant.secret}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        def answer(self, status, value=None):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def path_without_version(self):
            """The connector must use a version the published API has for that call; only the form is checked here."""
            found = re.fullmatch(r"/sdwan/v\d+\.\d+(/api/.+)", self.path)
            token = self.headers.get("Authorization", "").removeprefix("Bearer ")
            if token not in tenant.tokens:
                self.answer(401)
            elif not found:
                self.answer(404)
            elif found[1] == "/api/profile":
                tenant.tokens[token] = True
                self.answer(200, {"id": "p"})
            elif not tenant.tokens[token]:
                self.answer(403)
            else:
                return found[1]
            return None

        def do_GET(self):
            if path := self.path_without_version():
                value = tenant.get(path)
                self.answer(404 if value is None else 200, value)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            if self.path == "/auth/v1/oauth2/access_token":
                form = parse_qs(body)
                right = self.headers.get("Authorization") == expected and form == {
                    "grant_type": ["client_credentials"],
                    "scope": [f"tsg_id:{tenant.tsg}"],
                }
                if not right:
                    return self.answer(401)
                token = secrets.token_urlsafe(8)
                tenant.tokens[token] = False
                return self.answer(200, {"access_token": token, "expires_in": 899})
            if path := self.path_without_version():
                self.answer(
                    200, tenant.topology(json.loads(body))
                ) if path == "/api/topology" else self.answer(404)

        def log_message(self, *args):
            return

    with server(Handler) as (url, certificate):
        yield (
            tenant,
            {
                "ION_CLIENT_ID": tenant.client,
                "ION_CLIENT_SECRET": tenant.secret,
                "ION_TSG_ID": tenant.tsg,
                "ION_URL": url,
                "ION_AUTH_URL": url,
                "REQUESTS_CA_BUNDLE": certificate,
                "NO_PROXY": "127.0.0.1",
            },
        )
