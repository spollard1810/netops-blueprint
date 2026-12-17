"""Single-VM credentials. No secret on a command line or in installer output."""

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import time
from pathlib import Path

import requests

STATE = Path("state")
BASE = STATE / "identity"
CLIENT = BASE / "sync"
RECOVERY = STATE / "escrow"
CUSTODY = STATE / "external-custody"
ADMIN_FILE = Path("/run/netops/vault-admin.token")


def admin_token():
    """Use a short-lived operator token after the one-time bootstrap has been retired."""
    if not CUSTODY.exists():
        return json.loads((RECOVERY / "vault.json").read_text())["root_token"]
    with os.fdopen(os.open(ADMIN_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        meta = os.fstat(stream.fileno())
        if meta.st_uid or not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o077:
            raise ValueError("expected root-only operator token on tmpfs")
        token = stream.read().strip()
    info = vault("auth/token/lookup-self", token=token)["data"]
    if "root" in info["policies"] or not 0 < info["ttl"] <= 900:
        raise ValueError("use a scoped non-root token valid for at most 15 minutes")
    return token


def retire_bootstrap():
    """Finish a verified external Shamir ceremony. Never export, print or generate shares."""
    recovery = RECOVERY / "vault.json"
    if not (STATE / "installed").exists() or not (STATE / "vault-ready").exists():
        raise ValueError("finish installation before changing recovery custody")
    status = vault("sys/seal-status")
    if status["sealed"] or status["type"] != "shamir" or not 2 <= status["t"] < status["n"]:
        raise ValueError("verify a redundant external unseal quorum before retiring bootstrap")
    if CUSTODY.exists():
        unseal()
    else:
        root = json.loads(recovery.read_text())["root_token"]
        if vault("sys/rekey/init", token=root)["started"]:
            raise ValueError("finish rekey verification first")
        save(CUSTODY, {"cluster_id": status["cluster_id"], "threshold": status["t"]})
    if recovery.exists():
        root = json.loads(recovery.read_text())["root_token"]
        vault("auth/token/revoke-self", {}, root)
        recovery.unlink()
    print("External Vault quorum required on restart. Bootstrap token retired.")


def save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".new")
    with os.fdopen(
        os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8", newline="\n"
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


def ssl(*args):
    return subprocess.run(["openssl", *args], check=True, capture_output=True).stdout


def certificates(config):
    host = config["hostname"]
    days = config["certificate_days"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,251}", host) or not 7 <= days <= 365:
        raise ValueError("invalid hostname or lifetime")
    BASE.mkdir(mode=0o700, exist_ok=True)
    authority = BASE / "ca.crt"
    key = RECOVERY / "ca.key"
    RECOVERY.mkdir(mode=0o700, exist_ok=True)
    if not authority.exists():
        if (BASE / "data").exists() or key.exists():
            raise ValueError("Incomplete PKI; restore the original CA")
        ssl(
            "req",
            "-x509",
            "-newkey",
            "rsa:3072",
            "-nodes",
            "-days",
            "1825",
            "-subj",
            "/CN=NetOps local issuing CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-keyout",
            key,
            "-out",
            authority,
        )
    for folder, role in [
        ("vault", "server"),
        ("sync", "client"),
        ("controller", "server"),
        ("controller", "client"),
        ("awx", "client"),
        ("ui", "client"),
        ("web", "server"),
        ("ui", "server"),
    ]:
        dest = BASE / folder
        dest.mkdir(mode=0o700, exist_ok=True)
        if not (dest / "ca.crt").exists():
            shutil.copyfile(authority, dest / "ca.crt")
        crt, private = dest / (role + ".crt"), dest / (role + ".key")
        if crt.exists():
            ssl("x509", "-checkend", "86400", "-noout", "-in", crt)
            continue
        if folder in ("web", "ui") and role == "server" and Path("state/import").exists():
            for name in ["server.crt", "server.key", "ca.crt"]:
                shutil.copyfile(STATE / "import" / name, dest / name)
            ssl("verify", "-CAfile", dest / "ca.crt", "-verify_hostname", host, crt)
            if ssl("x509", "-in", crt, "-pubkey", "-noout") != ssl("pkey", "-in", private, "-pubout"):
                raise ValueError("certificate and private key differ")
            # UI also uses the local issuing CA for the internal Vault hop.
            if folder == "ui":
                shutil.copyfile(authority, dest / "ca.crt")
        else:
            ext = f"basicConstraints=critical,CA:FALSE\nextendedKeyUsage={role}Auth\n"
            if role == "server":
                ext += (
                    f"subjectAltName=DNS:{host},DNS:localhost,IP:127.0.0.1"
                    + (",DNS:vault" if folder == "vault" else "")
                    + (
                        ",IP:10.42.0.1,DNS:netops-machine.awx.svc.cluster.local"
                        if folder == "controller"
                        else ""
                    )
                    + "\n"
                )
            (BASE / "extensions").write_text(ext)
            ssl(
                "req",
                "-new",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-subj",
                f"/CN=netops-{folder}-{role}",
                "-keyout",
                private,
                "-out",
                BASE / "request",
            )
            ssl(
                "x509",
                "-req",
                "-in",
                BASE / "request",
                "-CA",
                authority,
                "-CAkey",
                key,
                "-CAcreateserial",
                "-out",
                crt,
                "-days",
                str(days),
                "-extfile",
                BASE / "extensions",
            )
    (BASE / "data").mkdir(mode=0o700, exist_ok=True)
    for path in [BASE / "data", BASE / "vault", *(BASE / "vault").iterdir()]:
        os.chown(path, 100, 1000)


def compose(*args):
    manifest = Path("deploy/appliance/identity.yaml")
    if Path("offline").exists():
        rendered = manifest.with_name("identity-offline.yaml")
        rendered.write_text(
            re.sub(r"image: \S+@sha256:", "image: netops.local/locked:", manifest.read_text())
        )
        manifest = rendered
    tag = next(
        line.split("=", 1)[1]
        for line in Path("state/foundation/compose.env").read_text().splitlines()
        if line.startswith("COMPOSE_PROJECT_NAME=")
    )
    profiles = (
        ["--profile", "controllers"]
        if json.loads((STATE / "platform.json").read_text())["controllers"]
        else []
    )
    subprocess.run(
        ["docker", "compose", "-p", tag + "-identity", "-f", manifest, *profiles, *args], check=True
    )


def vault(path, body=None, token=None):
    with requests.Session() as session:
        session.trust_env = False
        r = session.request(
            "GET" if body is None else "POST",
            "https://127.0.0.1:18201/v1/" + path,
            json=body,
            headers={"X-Vault-Token": token} if token else {},
            cert=(str(CLIENT / "client.crt"), str(CLIENT / "client.key")),
            verify=str(BASE / "ca.crt"),
            timeout=8,
            allow_redirects=False,
        )
        if not 200 <= r.status_code < 300:
            raise RuntimeError(f"Vault HTTP {r.status_code}")
        return r.json() if r.content else None


def unseal():
    for attempt in range(30):
        try:
            initialized = vault("sys/init")["initialized"]
            break
        except requests.ConnectionError:
            if attempt == 29:
                raise
            time.sleep(1)
    recovery = RECOVERY / "vault.json"
    if not initialized:
        if recovery.exists() or CUSTODY.exists() or (STATE / "vault-ready").exists():
            raise ValueError("Refusing to initialize missing Vault data")
        save(recovery, vault("sys/init", {"secret_shares": 1, "secret_threshold": 1}))
    status = vault("sys/seal-status")
    if CUSTODY.exists():
        pin = json.loads(CUSTODY.read_text())
        if status["sealed"]:
            raise ValueError("Vault sealed: custodians must unseal via the trusted UI")
        if status.get("cluster_id") != pin["cluster_id"] or status["t"] < pin["threshold"]:
            raise ValueError("changed Vault custody")
        return
    if status["sealed"]:
        if not recovery.exists() or status["t"] != 1:
            raise ValueError("Vault sealed: operator must supply escrowed key via UI")
        if vault("sys/unseal", {"key": json.loads(recovery.read_text())["keys"][0]})["sealed"]:
            raise ValueError("unseal failed")


def initialize(config):
    certificates(config)
    compose("up", "-d")
    unseal()
    if (STATE / "vault-ready").exists():
        return
    root = json.loads((RECOVERY / "vault.json").read_text())["root_token"]

    def put(path, body):
        return vault(path, body, root)

    if "netops/" not in vault("sys/mounts", token=root):
        put("sys/mounts/netops", {"type": "kv", "options": {"version": "2"}})
    for method in ["userpass", "approle"]:
        if method + "/" not in vault("sys/auth", token=root):
            put("sys/auth/" + method, {"type": method})
    put(
        "sys/policies/acl/source-editor",
        {
            "policy": 'path "netops/metadata/*" { capabilities = ["list", "read"] }\npath "netops/data/sources/*" { capabilities = ["read","create","update"] }\npath "netops/data/writers/*" { capabilities = ["read","create","update"] }\npath "netops/data/jobs/*" { capabilities = ["create","update"] }'
        },
    )
    put(
        "sys/policies/acl/source-reader",
        {"policy": 'path "netops/data/sources/*" { capabilities = ["read"] }'},
    )
    put(
        "auth/userpass/users/operator",
        {"password": password("vault"), "token_policies": ["source-editor"], "token_ttl": "20m"},
    )
    role = "auth/approle/role/collector"
    put(role, {"token_policies": ["source-reader"], "token_ttl": "3m", "token_max_ttl": "5m"})
    save(
        CLIENT / "login.json",
        {
            "role_id": vault(role + "/role-id", token=root)["data"]["role_id"],
            "secret_id": put(role + "/secret-id", {})["data"]["secret_id"],
        },
    )
    (STATE / "vault-ready").touch()


def credentials(name):
    login = json.loads((CLIENT / "login.json").read_text())
    token = vault("auth/approle/login", login)["auth"]["client_token"]
    try:
        return vault("netops/data/sources/" + name, token=token)["data"]["data"]
    finally:
        vault("auth/token/revoke-self", {}, token)
