"""Run the real Ansible link playbook against a loopback AWX contract double."""

import json
import os
import secrets
import ssl
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from netops_inventory.model import load
from tools.migration.bindings import compile_links


def main():
    token = secrets.token_hex(24)
    links = compile_links(
        load(Path("examples/awx/bindings.yml")), load(Path("examples/awx/operations.yml"))
    )
    credentials = {}
    saved = {}
    for link in links:
        for key in ("source_credential", "target_credential"):
            source = key == "source_credential"
            name = "HashiCorp Vault Secret Lookup" if source else link["type"]
            credentials[str(link[key])] = {
                "organization": link["organization"],
                "inputs": {"api_version": "v2"} if source else {},
                "summary_fields": {"credential_type": {"name": name}},
            }

    class Handler(BaseHTTPRequestHandler):
        def send(self, result, status=200):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

        def do_GET(self):
            from urllib.parse import parse_qs, urlsplit

            if self.headers.get("Authorization") != "Bearer " + token:
                return self.send_error(401)
            url = urlsplit(self.path)
            if url.path.startswith("/api/v2/credentials/"):
                return self.send(credentials[url.path.split("/")[-2]])
            if url.path == "/api/v2/credential_input_sources/":
                target = int(parse_qs(url.query)["target_credential"][0])
                records = [saved[target]] if target in saved else []
                return self.send({"count": len(records), "next": None, "results": records})
            self.send_error(404)

        def do_POST(self):
            if self.headers.get("Authorization") != "Bearer " + token:
                return self.send_error(401)
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            number = data["target_credential"]
            if number in saved or self.path != "/api/v2/credential_input_sources/":
                return self.send_error(409)
            saved[number] = data
            self.send(data, 201)

        def log_message(self, *args):
            return

    with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Handler) as server:
        cert, key = Path(tmp) / "cert.pem", Path(tmp) / "key.pem"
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
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            check=True,
            capture_output=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin = f"https://127.0.0.1:{server.server_port}"
        env = dict(
            os.environ,
            CONTROLLER_OAUTH_TOKEN=token,
            CONTROLLER_HOST=origin,
            SSL_CERT_FILE=str(cert),
            NO_PROXY="127.0.0.1",
        )
        import re

        def launch(approval="", blocked=False):
            result = subprocess.run(
                [
                    "ansible-playbook",
                    "-i",
                    "localhost,",
                    "automation/credential-links.yml",
                    "-e",
                    "policy_dir=examples/awx",
                    "-e",
                    f"approval={approval}",
                ],
                env=env,
                capture_output=True,
                timeout=90,
            )
            if (result.returncode != 0) != blocked or token.encode() in result.stdout + result.stderr:
                raise RuntimeError(
                    "unexpected playbook result: "
                    + result.stdout.decode().replace(token, "[redacted]")[-1200:]
                )

            return result.stdout

        try:
            plan = launch()
            digest = re.search(rb'"sha256": "([a-f0-9]{64})"', plan)[1].decode()
            assert not saved
            launch(digest)
            assert len(saved) == 3
            for link in links:
                assert saved[link["target_credential"]] == {
                    k: link[k]
                    for k in ("source_credential", "target_credential", "metadata", "input_field_name")
                }
            launch(digest)
            saved[303]["source_credential"] = 201
            launch(digest, blocked=True)
            assert saved[303]["source_credential"] == 201
            print("PASS: AWX mock plan, apply, converged replay, conflicting link refused")
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    main()
