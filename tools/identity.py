"""A check that OpenBao is still the same store, and a small HTTP client.

OpenBao runs as a Compose service. `automation/openbao.sh` initializes it and sets up policies; this module
only checks that the same cluster still answers (so a wiped volume is never silently re-initialized) and reads
secrets with AppRole logins. Clients reach OpenBao through Caddy, which holds the only certificate authority.
"""

import json
import os
import secrets
from pathlib import Path

import requests

from . import credentials

STATE = Path("state")
CUSTODY = STATE / "external-custody"
COLLECTOR = STATE / "identity" / "sync" / "login.json"
CADDY_ROOT = STATE / "foundation" / "caddy-root.crt"


def save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".new")
    with os.fdopen(
        os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8", newline="\n"
    ) as out:
        out.write(value if isinstance(value, str) else json.dumps(value, sort_keys=True))
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(path)


def password(name):
    path = STATE / (name + ".password")
    if not path.exists():
        save(path, secrets.token_urlsafe(28))
    return path.read_text()


def bao(path, body=None, token=None):
    """One OpenBao API call. BAO_ADDR and BAO_CACERT override the Caddy address and root certificate."""
    base = os.environ.get("BAO_ADDR", "https://openbao.netops.internal:8443").rstrip("/")
    with requests.Session() as session:
        session.trust_env = False
        r = session.request(
            "GET" if body is None else "POST",
            f"{base}/v1/{path}",
            json=body,
            headers={"Authorization": "Bearer " + token} if token else {},
            verify=os.environ.get("BAO_CACERT", str(CADDY_ROOT)),
            timeout=8,
            allow_redirects=False,
        )
        if not 200 <= r.status_code < 300:
            raise RuntimeError(f"OpenBao HTTP {r.status_code}")
        return r.json() if r.content else None


def custody():
    """Check the seal status against the pinned cluster and return it. Never initializes or unlocks.

    The first unlocked check pins the cluster id in state/external-custody. After that, missing data or a different
    cluster stops the operation instead of starting a new store.
    """
    if not bao("sys/init")["initialized"]:
        if CUSTODY.exists():
            raise ValueError("Refusing to start with missing OpenBao data; restore the original volume")
        raise ValueError("OpenBao is not initialized: run sh automation/openbao.sh init")
    status = bao("sys/seal-status")
    if not status["sealed"]:
        if not CUSTODY.exists():
            save(CUSTODY, {"cluster_id": status["cluster_id"]})
        elif status["cluster_id"] != json.loads(CUSTODY.read_text())["cluster_id"]:
            raise ValueError("this is not the OpenBao this installation was set up with")
    return status


def read(paths, login):
    """Read KV v2 secrets with one AppRole login (`role_id`, `secret_id`). Returns {path: {field: value}}."""
    mount = credentials.load()["mount"]
    token = bao("auth/approle/login", login)["auth"]["client_token"]
    try:
        return {p: bao(f"{mount}/data/{p}", token=token)["data"]["data"] for p in paths}
    finally:
        bao("auth/token/revoke-self", {}, token)


def source(name):
    """Feed credentials of one registered source, via the collector AppRole saved by openbao.sh."""
    path = credentials.load()["collector"] + "/" + name
    return read([path], json.loads(COLLECTOR.read_text()))[path]
