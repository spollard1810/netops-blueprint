"""A small ClearPass: the calls connectors/clearpass uses, with the real API's rules. No real server is contacted.

Rules kept from the published API (6.11 and 6.14): the login is JSON, never a form; a page has 1 to 1000 rows, 25 unless
asked; `count` only with calculate_count; what a device is only from 6.14 on and only with profile_details.
"""

import json
import secrets
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from lab.https import server

SAMPLE = Path(__file__).resolve().parents[1] / "connectors/clearpass/sample.json"
KNOWN = {"filter", "sort", "offset", "limit", "calculate_count"}


class ClearPass:
    client, secret = "netops", secrets.token_urlsafe(16)

    def __init__(self):
        self.endpoints = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.profiles = True  # False: a version before 6.14
        self.may_read = True
        self.tokens, self.calls = set(), []
        self.between = lambda: None  # what happens in ClearPass while somebody reads the list

    def page(self, query):
        new = {"profile_details", "nad_details"} if self.profiles else set()
        if query.keys() - KNOWN - new:
            return 422, None
        start, size = int(query.get("offset", 0)), int(query.get("limit", 25))
        if not 1 <= size <= 1000 or query.get("sort", "+id") != "+id":
            return 422, None
        rows = self.endpoints[start : start + size]
        if query.get("profile_details") != "true":
            rows = [{name: value for name, value in row.items() if name != "profile"} for row in rows]
        answer = {"_links": {"self": {"href": "/api/endpoint"}}, "_embedded": {"items": rows}}
        if query.get("calculate_count") == "true":
            answer["count"] = len(self.endpoints)
        self.between()
        return 200, answer


@contextmanager
def simulator():
    """(ClearPass, environment for the connector)"""
    state = ClearPass()

    class Handler(BaseHTTPRequestHandler):
        def answer(self, status, value=None):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path != "/api/oauth":
                return self.answer(404)
            if self.headers.get("Content-Type") != "application/json":
                return self.answer(415)
            wanted = {
                "grant_type": "client_credentials",
                "client_id": state.client,
                "client_secret": state.secret,
            }
            if json.loads(body) != wanted:
                return self.answer(400, {"error": "invalid_client"})
            token = secrets.token_hex(8)
            state.tokens.add(token)
            self.answer(200, {"access_token": token, "expires_in": 28800, "token_type": "Bearer"})

        def do_GET(self):
            parts = urlsplit(self.path)
            if self.headers.get("Authorization", "").removeprefix("Bearer ") not in state.tokens:
                return self.answer(401)
            if parts.path != "/api/endpoint":
                return self.answer(404)
            if not state.may_read:
                return self.answer(403)
            query = dict(parse_qsl(parts.query))
            state.calls.append(query)
            self.answer(*state.page(query))

        def log_message(self, *args):
            return

    with server(Handler) as (url, certificate):
        yield (
            state,
            {
                "CLEARPASS_URL": url,
                "CLEARPASS_CLIENT_ID": state.client,
                "CLEARPASS_CLIENT_SECRET": state.secret,
                "CLEARPASS_CA": certificate,
            },
        )
