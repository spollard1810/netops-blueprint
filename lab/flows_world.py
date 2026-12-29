"""Lab only: what Node-RED talks to, in one small server (lab/flows_check.sh): Semaphore, Gitea and Okta on 3000, NetBox on
8080, a mail server on 2525.

Some names make it misbehave: it sends the login back or a web page, sends the caller elsewhere, never answers, or takes a job
and says it failed."""

import base64
import json
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import StreamRequestHandler, ThreadingTCPServer
from urllib.parse import parse_qs

TASKS = []
MAILS = []
FOLLOWED = []  # requests that arrived where a redirect pointed
LOGINS = {3000: "Bearer semaphore-marker-93c1", 8080: "Bearer netbox-marker-5d2e"}
PROXY = "Basic " + base64.b64encode(b"company:proxy-marker").decode()
OKTA = "Basic " + base64.b64encode(b"flows:okta-marker").decode()
TLS = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
TLS.load_cert_chain("/okta.crt", "/okta.key")
ADDRESSES = {"192.0.2.1": ["access-01"], "192.0.2.2": ["access-02", "other-vrf-02"]}


def gitea(login):
    """Who is signed in with `Basic NAME:PASSWORD`, as Gitea sees it (services/auth/basic.go). Everybody's password is `right`.
    `token-of-NAME` is a token: then the name in front of it means nothing."""
    name, _, password = base64.b64decode(login.removeprefix("Basic ")).decode().partition(":")
    if password.startswith("token-of-"):
        return password.removeprefix("token-of-")
    return name.lower() if name and password == "right" else None


def okta(code):
    """What Okta gives for the code `code-of-NAME`. As a custom authorization server does it, the ID token does not say the name:
    that is only at the address for the user."""
    now = int(time.time())
    claims = {
        "iss": "https://okta.example",
        "sub": "00u1",
        "aud": "flows",
        "iat": now,
        "exp": now + 300,
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return {"access_token": "access-of-" + code.removeprefix("code-of-"), "id_token": f"e30.{body}."}


class World(BaseHTTPRequestHandler):
    def answer(self, value, status=200, reason=None):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status, reason)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def elsewhere(self, status):
        self.send_response(status)
        self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_CONNECT(self):
        """As the company proxy, which also answers for what is behind it."""
        if self.headers.get("Proxy-Authorization") != PROXY:
            return self.answer({}, 407)
        self.send_response(200)
        self.end_headers()
        if self.path.endswith(":443"):
            self.connection = TLS.wrap_socket(self.connection, server_side=True)
            self.rfile, self.wfile = self.connection.makefile("rb"), self.connection.makefile("wb", 0)
        self.close_connection = False

    def do_GET(self):
        login = self.headers.get("Authorization") or ""
        if self.path.startswith("/never/"):
            return time.sleep(60)
        if self.path == "/started":
            return self.answer(TASKS)
        if self.path == "/followed":
            return self.answer(FOLLOWED)
        if self.path == "/elsewhere":
            FOLLOWED.append("GET")
            return self.answer({})
        if self.path == "/mails":
            return self.answer(MAILS)
        if self.headers.get("Host") == "outside.example":
            return self.answer(b"by proxy")
        if self.path == "/api/v1/user":
            name = gitea(login)
            return self.answer({"login": name}) if name else self.answer({}, 401)
        if self.path == "/oauth2/v1/userinfo":
            name = login.removeprefix("Bearer access-of-")
            if name == "page":
                return self.answer(b"<p>Blocked by the company proxy</p>")
            return self.answer({"sub": "00u1"} | ({"preferred_username": name} if name else {}))
        if login != LOGINS[self.server.server_port]:
            return self.answer({}, 401)
        if self.path == "/api/echo/":
            return self.answer({"you sent": login})
        if self.path == "/api/broken/":
            return self.answer({"detail": login}, 500, login)
        if self.path == "/api/garbled/":
            return self.answer(b"<p>invalid-marker</p>")
        if self.path == "/api/garbled-echo/":
            return self.answer(f"<p>{login}</p>".encode())
        if self.path == "/api/moved/":
            return self.elsewhere(302)
        if self.path.startswith("/api/ipam/ip-addresses/?address="):
            names = ADDRESSES.get(self.path.partition("=")[2], [])
            rows = [{"assigned_object": {"device": {"name": name}}} for name in names]
            return self.answer({"count": len(rows), "results": rows})
        if self.path == "/api/projects":
            return self.answer([{"id": 7, "name": "NetOps actions"}])
        if self.path == "/api/project/7/templates":
            names = ("port_show", "port_bounce")
            return self.answer([{"id": n, "name": name} for n, name in enumerate(names)])
        task = TASKS[int(self.path.split("/")[5])]
        if self.path.endswith("/output"):
            if task["job"] == 0:
                return self.answer(
                    [
                        {"output": line}
                        for line in (
                            "TASK [Show the port] ***",
                            'ok: [access-01] => {"msg": {"show interfaces Gi1/0/1": ["line is up"]}}',
                            "TASK [another task] ***",
                            'ok: [access-01] => {"msg": "unrelated output"}',
                            "PLAY RECAP ***",
                        )
                    ]
                )
            return self.answer(
                [{"output": '"msg": "netops refused the change (rc=1): port refused: leads away"'}]
            )
        asset = task["answers"]["asset"]
        self.answer({"status": {"refuses": "error", "slow": "running"}.get(asset, "success")})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        login = self.headers.get("Authorization") or ""
        if self.path == "/oauth2/v1/token":
            form = parse_qs(body)
            known = login == OKTA or form.get("client_secret") == ["okta-marker"]
            return self.answer(okta(form["code"][0]) if known else {}, 200 if known else 401)
        body = json.loads(body)
        if self.path == "/elsewhere":
            FOLLOWED.append("POST")
            return self.answer({})
        if login != LOGINS[3000]:
            return self.answer({}, 401)
        answers = json.loads(body["environment"])
        if answers["asset"] == "turned-down":
            return self.answer({"error": login}, 400, login)
        if answers["asset"] == "moved":
            return self.elsewhere(307)
        TASKS.append({"job": body["template_id"], "answers": answers})
        if answers["asset"] == "lost":  # the job exists, and the caller cannot know
            return self.answer({"error": login}, 502, login)
        self.answer({"id": len(TASKS) - 1, "status": "waiting"}, 201)

    def log_message(self, *_):
        pass


class Mail(StreamRequestHandler):
    """Takes every mail."""

    def handle(self):
        self.wfile.write(b"220 lab\r\n")
        for line in self.rfile:
            answer = b"250 taken\r\n"
            if line.upper().startswith(b"DATA"):
                self.wfile.write(b"354 go on\r\n")
                MAILS.append(b"".join(iter(self.rfile.readline, b".\r\n")).decode())
            elif line.upper().startswith(b"QUIT"):
                answer = b"221 bye\r\n"
            self.wfile.write(answer)


for port in (3000, 8080):
    threading.Thread(target=ThreadingHTTPServer(("", port), World).serve_forever).start()
threading.Thread(target=ThreadingTCPServer(("", 2525), Mail).serve_forever).start()
