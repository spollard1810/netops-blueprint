"""Loopback host of the visual API template editor. Run from the checkout root: python -m netops.api_editor.

It reads examples, assets and approved profiles, and reports access to local syslog. Only an account that netops.api_access
grants may start it, and every API call needs the token in the printed address. A live test needs
--test-profile: the credentials in this process environment then only ever go to that one profile, as it was
at startup.
"""

import argparse
import json
import math
import os
import re
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from netops import api_access, api_fetch, api_job, api_mapping, api_schema, api_transforms

HOST = "127.0.0.1"
MAX_BODY = 2 * 1024 * 1024
ASSETS = Path("tools/api_editor")
EXAMPLES = Path("examples/api")
PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/editor.js": ("editor.js", "text/javascript; charset=utf-8"),
    "/editor.css": ("editor.css", "text/css; charset=utf-8"),
}
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
# The profile's URL, authentication type and key header stay on this side.
PROFILE_KEYS = ("id", "path", "owner", "timeout", "rate", "max_pages", "query", "headers")


def _pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _finite(text):
    number = float(text)
    if not math.isfinite(number):
        raise ValueError
    return number


def _constant(_):
    raise ValueError


def strict_json(data):
    """UTF-8 JSON without duplicate keys or non-finite numbers."""
    try:
        text = data.decode() if isinstance(data, bytes) else data
        return json.loads(text, object_pairs_hook=_pairs, parse_float=_finite, parse_constant=_constant)
    except (ValueError, RecursionError):
        raise ValueError("invalid JSON") from None


def _config(server, allowed):
    return {
        # profiles() refuses a repeated key and an id that differs from its key.
        "profiles": [
            {key: profile[key] for key in PROFILE_KEYS}
            for name, profile in api_fetch.profiles().items()
            if name in allowed
        ],
        "test_profile": server.test_profile and server.test_profile["id"],
        "expires_in": server.session.expires_in(),
        "destinations": api_mapping.destinations(),
        "transforms": api_transforms.catalog(),
        "example": {
            "spec": (EXAMPLES / "openapi.json").read_text(encoding="utf-8"),
            "sample": (EXAMPLES / "sample.json").read_text(encoding="utf-8"),
            "definition": strict_json((EXAMPLES / "device_inventory.json").read_bytes()),
        },
    }


def _discover(server, text, sample):
    return {"operations": api_schema.discover(text, sample)}


def _drift(server, old, new):
    return {"changes": api_schema.drift(old, new)}


def _preview(server, definition, sample):
    return api_mapping.convert(definition, [strict_json(sample)])


def _test(server, definition):
    profile = server.test_profile
    if profile is None:
        raise ValueError("live test is disabled; restart the editor with --test-profile")
    api_mapping.validate(definition)
    if definition["profile"] != profile["id"]:
        raise ValueError("definition profile is not the test profile")
    result = api_mapping.convert(definition, api_fetch.fetch(definition, profile))
    # Live records never reach the browser.
    return {
        "count": len(result["records"]),
        "errors": result["errors"],
        "warnings": result["warnings"],
        "transaction_id": result["transaction_id"],
    }


def _export(server, definition):
    # proposal() validates: an invalid definition is never handed back.
    job = api_job.proposal(definition)
    return {"definition": definition, "job": job}


def _lock(server):
    server.session.revoke()
    return {"locked": True}


# Path to handler and the exact members, with their types, of its request object.
ACTIONS = {
    "/api/discover": (_discover, {"text": str, "sample": bool}),
    "/api/drift": (_drift, {"old": dict, "new": dict}),
    "/api/preview": (_preview, {"definition": dict, "sample": str}),
    "/api/test": (_test, {"definition": dict}),
    "/api/export": (_export, {"definition": dict}),
    "/api/lock": (_lock, {}),
}


def _audit(action, status):
    """Only fixed actions and numeric fields. The UID identifies the launcher, not a remote caller."""
    import syslog

    syslog.syslog(
        syslog.LOG_AUTHPRIV | syslog.LOG_INFO,
        f"netops-editor uid={os.getuid()} action={action} status={status}",
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "netops-editor"
    sys_version = ""
    timeout = 30

    def log_message(self, *args):
        """Never log request lines, headers, bodies or exceptions."""

    def send_error(self, code, message=None, explain=None):
        # The base class quotes the request line in its error page.
        self._refuse(code, "request rejected")

    def do_GET(self):
        if not self._local():
            self._refuse(403, "request refused")
        elif self.path.startswith("/api/"):
            if (allowed := self._authorize()) is None:
                return
            if self.path != "/api/config":
                return self._refuse(404, "not found")
            self._answer(partial(_config, self.server, allowed))
        elif self.path in PAGES:
            name, content_type = PAGES[self.path]
            try:
                body = (ASSETS / name).read_bytes()
            except OSError:
                self._refuse(404, "not found")
            else:
                self._send(200, body, content_type)
        else:
            self._refuse(404, "not found")

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1
            or not re.fullmatch("[0-9]{1,9}", lengths[0])
            or "Transfer-Encoding" in self.headers
        ):
            return self._refuse(400, "invalid request length")
        if int(lengths[0]) > MAX_BODY:
            return self._refuse(413, "request is too large")
        # Read before refusing: closing with unread data resets the connection and loses the answer.
        body = self.rfile.read(int(lengths[0]))
        if (
            not self._local()
            or self.headers.get_all("Origin") != [self.server.origin]
            or self.headers.get_all("X-NetOps") != ["editor"]
        ):
            return self._refuse(403, "request refused")
        if self._authorize() is None:
            return
        if self.path not in ACTIONS:
            return self._refuse(404, "not found")
        if self.headers.get_content_type() != "application/json":
            return self._refuse(415, "request must be JSON")
        action, members = ACTIONS[self.path]
        self._answer(partial(self._act, action, members, body))

    def _act(self, action, members, body):
        request = strict_json(body)
        if (
            not isinstance(request, dict)
            or request.keys() != members.keys()
            or any(type(request[name]) is not kind for name, kind in members.items())
        ):
            raise ValueError("invalid request members")
        return action(self.server, **request)

    def _authorize(self):
        """The profiles this request may see, or None after refusing it."""
        try:
            return self.server.session.authorize(self.headers.get_all("X-Editor-Session", []))
        except api_access.Denied:
            self._refuse(403, "editor session refused; restart the editor")

    def _local(self):
        """Addressed to exactly this server (no DNS rebinding), not sent by another origin, and no header
        given twice."""
        names = [name.lower() for name in self.headers.keys()]
        return (
            len(names) == len(set(names))
            and self.headers.get_all("Host") == [self.server.authority]
            and self.headers.get_all("Origin", [self.server.origin]) == [self.server.origin]
            and self.headers.get("Sec-Fetch-Site", "none") in ("none", "same-origin")
        )

    def _answer(self, produce):
        try:
            status, result = 200, produce()
        except ValueError as error:
            # A plain ValueError carries a static message; its subclasses can quote the input.
            message = str(error) if type(error) is ValueError else "invalid request"
            status, result = 400, {"error": message}
        except Exception:
            status, result = 500, {"error": "request failed"}
        self._send(status, json.dumps(result, allow_nan=False).encode())

    def _refuse(self, status, message):
        self._send(status, json.dumps({"error": message}).encode())

    def _send(self, status, body, content_type="application/json; charset=utf-8"):
        path = getattr(self, "path", "")
        if status == 403:
            _audit("denied", status)
        elif self.command == "POST" and path in ("/api/test", "/api/export", "/api/lock"):
            _audit(path.removeprefix("/api/"), status)
        self.send_response(status)
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


class EditorServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR would let another process bind the same port.
    allow_reuse_address = False

    def __init__(self, port=0, test_profile=None):
        # Who may start is settled before any profile is read or a port is opened.
        self.session = api_access.Session(test_profile)
        self.test_profile = None
        if test_profile is not None:
            self.test_profile = api_fetch.profiles().get(test_profile)
            if self.test_profile is None:
                raise ValueError("test profile is not approved")
        super().__init__((HOST, port), Handler)
        self.authority = f"{HOST}:{self.server_port}"
        self.origin = f"http://{self.authority}"

    def handle_error(self, request, client_address):
        """No traceback: it can quote request data."""


def main():
    parser = argparse.ArgumentParser(prog="python -m netops.api_editor")
    parser.add_argument("--port", type=int, default=0, choices=range(65536), metavar="PORT")
    parser.add_argument(
        "--test-profile", metavar="ID", help="approved profile that a live test may call"
    )
    args = parser.parse_args()
    try:
        server = EditorServer(args.port, args.test_profile)
    except (api_access.Denied, ValueError) as error:
        if os.name == "posix":
            _audit("start", 403)
        parser.error(str(error))
    except OSError:
        parser.error("cannot open the loopback port")
    with server:
        _audit("start", 200)
        # A fragment stays in the browser: it is in no request line, Referer or server log.
        print(f"{server.origin}/#session={server.session.token}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
