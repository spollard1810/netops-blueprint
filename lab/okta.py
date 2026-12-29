"""Lab only: a stand-in for Okta, as strict where it matters. It has no login page: LOGIN says who signs in.

    python lab/okta.py serve FOLDER     FOLDER: config.json, tls.crt, tls.key, login (the name of who signs in now)
    config.json: {"issuer": "https://okta.lab", "clients": {ID: {"secret": ..., "redirect": ...}}}

Same paths, errors and status codes as Okta's organization authorization server, from its public API reference.
"""

import base64
import json
import secrets
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CODES, TOKENS = {}, {}
SCOPES = ("openid", "email", "profile", "address", "phone", "offline_access", "groups")
# An ID token that comes with an access token is thin: the rest is only at /userinfo (Okta, "Scope-dependent claims").
THIN = {"openid": ("sub",), "email": ("email",), "profile": ("name", "preferred_username")}


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def number(value):
    return b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def signed(claims):
    parts = [b64(json.dumps(part).encode()) for part in ({"alg": "RS256", "kid": "lab"}, claims)]
    text = ".".join(parts)
    return text + "." + b64(KEY.sign(text.encode(), padding.PKCS1v15(), hashes.SHA256()))


class Okta(BaseHTTPRequestHandler):
    folder = Path()

    @property
    def config(self):
        return json.loads((self.folder / "config.json").read_text())

    def answer(self, status, body, **headers):
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html" if isinstance(body, str) else "application/json")
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def person(self):
        login = (self.folder / "login").read_text().strip()
        first = login.split("@")[0]
        return {
            "sub": "00u" + first,
            "preferred_username": login,
            "email": login,
            "email_verified": True,
            "name": first.title() + " Example",
            "given_name": first.title(),
            "family_name": "Example",
        }

    def do_GET(self):
        url, issuer = urlsplit(self.path), self.config["issuer"]
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        if url.path == "/.well-known/openid-configuration":
            base = issuer + "/oauth2/v1"
            return self.answer(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": base + "/authorize",
                    "token_endpoint": base + "/token",
                    "userinfo_endpoint": base + "/userinfo",
                    "jwks_uri": base + "/keys",
                    "scopes_supported": SCOPES,
                    "response_types_supported": ["code"],
                    "subject_types_supported": ["public"],
                    "id_token_signing_alg_values_supported": ["RS256"],
                    "token_endpoint_auth_methods_supported": [
                        "client_secret_basic",
                        "client_secret_post",
                    ],
                },
            )
        if url.path == "/oauth2/v1/keys":
            public = KEY.public_key().public_numbers()
            return self.answer(
                200,
                {
                    "keys": [
                        {
                            "kty": "RSA",
                            "alg": "RS256",
                            "use": "sig",
                            "kid": "lab",
                            "n": number(public.n),
                            "e": number(public.e),
                        }
                    ]
                },
            )
        if url.path == "/oauth2/v1/userinfo":
            who = TOKENS.get(self.headers.get("Authorization", "").removeprefix("Bearer "))
            return self.answer(200, who) if who else self.answer(401, {"error": "invalid_token"})
        if url.path == "/oauth2/v1/authorize":
            client = self.config["clients"].get(query.get("client_id"))
            if not client:
                return self.answer(
                    400, "<html><h1>400</h1>Invalid value for 'client_id' parameter.</html>"
                )
            if query.get("redirect_uri") != client["redirect"]:
                return self.answer(
                    400,
                    "<html><h1>400</h1>The 'redirect_uri' parameter must be a Login redirect URI in "
                    "the client app settings.</html>",
                )
            back = {"state": query.get("state", "")}
            scopes = query.get("scope", "").split()
            if query.get("response_type") != "code":
                back |= {
                    "error": "unsupported_response_type",
                    "error_description": "The response type is not supported by the authorization server.",
                }
            elif not scopes or set(scopes) - set(SCOPES):
                back |= {
                    "error": "invalid_scope",
                    "error_description": "One or more scopes are not configured for the authorization server resource.",
                }
            elif (self.folder / "login").read_text().strip() in client.get("refuse", []):
                back |= {
                    "error": "access_denied",
                    "error_description": "User is not assigned to the client application.",
                }
            else:
                back["code"] = secrets.token_urlsafe(16)
                CODES[back["code"]] = (
                    query["client_id"],
                    query["redirect_uri"],
                    query.get("nonce"),
                    self.person(),
                    scopes,
                )
            return self.answer(302, "", Location=f"{query['redirect_uri']}?{urlencode(back)}")
        self.answer(404, {"errorCode": "E0000007"})

    def do_POST(self):
        form = {
            k: v[0]
            for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()
        }
        client, secret = form.get("client_id"), form.get("client_secret")
        if self.headers.get("Authorization", "").startswith("Basic "):
            client, _, secret = (
                base64.b64decode(self.headers["Authorization"][6:]).decode().partition(":")
            )
        known = self.config["clients"].get(client)
        if not known or not secrets.compare_digest(known["secret"], secret or ""):
            return self.answer(
                401,
                {
                    "error": "invalid_client",
                    "error_description": "The client secret supplied is invalid.",
                },
            )
        if form.get("grant_type") != "authorization_code":
            return self.answer(
                400,
                {
                    "error": "unsupported_grant_type",
                    "error_description": "The authorization grant type is not supported by the authorization server.",
                },
            )
        code = CODES.pop(form.get("code"), None)
        if not code or code[:2] != (client, form.get("redirect_uri")):
            return self.answer(
                400,
                {
                    "error": "invalid_grant",
                    "error_description": "The authorization code is invalid or has expired.",
                },
            )
        now, token = int(time.time()), secrets.token_urlsafe(24)
        nonce, who, scopes = code[2:]
        TOKENS[token] = who
        claims = {name: who[name] for scope in scopes for name in THIN.get(scope, ())}
        claims |= {"iss": self.config["issuer"], "aud": client, "iat": now, "exp": now + 3600}
        given = {
            "token_type": "Bearer",
            "expires_in": 3600,
            "access_token": token,
            "scope": " ".join(scopes),
        }
        if "openid" in scopes:
            given["id_token"] = signed(claims | ({"nonce": nonce} if nonce else {}))
        self.answer(200, given)


if __name__ == "__main__":
    Okta.folder = Path(sys.argv[2])
    server = ThreadingHTTPServer(("", 443), Okta)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(Okta.folder / "tls.crt", Okta.folder / "tls.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
