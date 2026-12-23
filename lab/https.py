"""One HTTPS server for the simulated systems of the lab, with a certificate made for the occasion."""

import ssl
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from http.server import HTTPServer
from pathlib import Path


@contextmanager
def server(handler, host="127.0.0.1", port=0):
    """(url, path of the certificate to trust) while the block runs."""
    with tempfile.TemporaryDirectory() as temp, HTTPServer((host, port), handler) as listener:
        certificate, key = Path(temp, "lab.pem"), Path(temp, "lab.key")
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
            ]
            + ["-addext", f"subjectAltName=IP:{host}", "-keyout", str(key), "-out", str(certificate)],
            check=True,
            capture_output=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        listener.socket = context.wrap_socket(listener.socket, server_side=True)
        worker = threading.Thread(target=listener.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield f"https://{host}:{listener.server_port}", str(certificate)
        finally:
            listener.shutdown()
            worker.join()
