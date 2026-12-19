"""Local Vault UI lab. No operational targets, credentials or AWX access."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path

import requests
import yaml
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "lab/generated/identity"
URL = "https://127.0.0.1:18200"


def compose(*args, data=None, check=True):
    return subprocess.run(
        ["docker", "compose", "-p", "netops-identity-lab", "-f", "lab/identity.compose.yml", *args],
        stdin=subprocess.DEVNULL if data is None else None,
        cwd=ROOT,
        env=dict(
            os.environ,
            IDENTITY_DIR=WORK.as_posix(),
            IDENTITY_UID=str(os.getuid() if os.name == "posix" else 0),
        ),
        input=data,
        capture_output=True,
        check=check,
        timeout=90,
    )


def certificates():
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=WORK, check=True, capture_output=True, timeout=30)

    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "2",
        "-subj",
        "/CN=NetOps disposable lab",
        "-keyout",
        "ca.key",
        "-out",
        "ca.crt",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
    )
    for name in ("ui", "controller", "vault"):
        folder = WORK / name
        folder.mkdir(mode=0o700)
        shutil.copyfile(WORK / "ca.crt", folder / "ca.crt")
        for role in ["server"] if name == "vault" else ["server", "client"]:
            subject = f"{name}-{role}"
            options = f"basicConstraints=critical,CA:FALSE\nextendedKeyUsage={role}Auth\n"
            if role == "server":
                options += (
                    "subjectAltName=DNS:vault\n" if name == "vault" else "subjectAltName=IP:127.0.0.1\n"
                )
            (WORK / "ext").write_text(options)
            openssl(
                "req",
                "-new",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-subj",
                f"/CN={subject}",
                "-keyout",
                f"{name}/{role}.key",
                "-out",
                "req.csr",
            )
            openssl(
                "x509",
                "-req",
                "-in",
                "req.csr",
                "-CA",
                "ca.crt",
                "-CAkey",
                "ca.key",
                "-CAcreateserial",
                "-out",
                f"{name}/{role}.crt",
                "-days",
                "1",
                "-extfile",
                "ext",
            )
    (WORK / "ca.key").unlink()


def exercise():
    client = requests.Session()
    client.trust_env = False
    client.verify = str(WORK / "ca.crt")
    retry = Retry(total=5, backoff_factor=0.2, status_forcelist=[502, 503], allowed_methods={"GET"})
    client.mount(URL, HTTPAdapter(max_retries=retry))

    def post(path, **body):
        response = client.post(URL + "/v1/" + path, json=body, timeout=10, allow_redirects=False)
        response.raise_for_status()
        return response.json() if response.content else None

    response = client.get(URL + "/v1/sys/init", timeout=5)
    response.raise_for_status()
    if response.json()["initialized"]:
        raise RuntimeError("expected a fresh in-memory lab")
    keys = post("sys/init", secret_shares=1, secret_threshold=1)
    post("sys/unseal", key=keys["keys"][0])
    client.headers["X-Vault-Token"] = keys["root_token"]
    post("sys/mounts/netops", type="kv", options={"version": "2"})
    post("sys/auth/userpass", type="userpass")
    post("sys/auth/approle", type="approle")
    policy = 'path "netops/metadata/*" { capabilities = ["list", "read"] }\n'
    policy += 'path "netops/data/poc/*" { capabilities = ["create", "read", "update"] }'
    post("sys/policies/acl/lab-editor", policy=policy)
    password = secrets.token_urlsafe(20)
    post(
        "auth/userpass/users/operator",
        password=password,
        token_policies=["lab-editor"],
        token_ttl="15m",
    )
    # One Vault secret per role, exactly as gitops/awx/credential-input-sources.yml links it into AWX.
    links = {
        link["metadata"]["secret_path"]: link
        for link in yaml.safe_load(
            (ROOT / "gitops/awx/credential-input-sources.yml").read_text(encoding="utf-8")
        )["credential_input_sources"]
    }
    probe = (
        compose("--profile", "test", "run", "--rm", "-d", "--entrypoint", "sleep", "probe", "180")
        .stdout.decode()
        .strip()
    )

    def machine(path, *, token=None, body=None, expected=200):
        config = 'cacert = "/tmp/ca.crt"\nsilent\nshow-error\n'
        if token:
            config += f'header = "X-Vault-Token: {token}"\n'
        if body:
            config += "data = " + json.dumps(json.dumps(body)) + "\n"
        url = "https://127.0.0.1:8443/v1/" + path
        run = subprocess.run(
            ["docker", "exec", "-i", probe, "curl", "-w", "\\n%{http_code}", "-K", "-", url],
            input=config.encode(),
            capture_output=True,
            check=True,
            timeout=15,
        )
        content, status = run.stdout.rsplit(b"\n", 1)
        if int(status) != expected:
            raise RuntimeError(f"unexpected response {status.decode()} for {path}")
        return json.loads(content)

    denied = subprocess.run(
        [
            "docker",
            "exec",
            probe,
            "curl",
            "--cacert",
            "/tmp/ca.crt",
            "-sS",
            "https://vault:8200/v1/sys/init",
        ],
        capture_output=True,
        timeout=10,
    )
    if denied.returncode == 0 or b"certificate required" not in denied.stderr.lower():
        raise RuntimeError("expected client-certificate rejection")
    for link in links.values():
        meta = link["metadata"]
        role = meta["secret_path"].rsplit("/", 1)[-1]
        path = meta["secret_backend"] + "/data/" + meta["secret_path"]
        field = meta["secret_key"]
        post("sys/policies/acl/" + role, policy=f'path "{path}" {{ capabilities = ["read"] }}')
        base = "auth/approle/role/" + role
        post(base, token_policies=[role], token_ttl="2m", token_max_ttl="3m")
        role_id = client.get(URL + "/v1/" + base + "/role-id", timeout=5).json()["data"]["role_id"]
        secret_id = post(base + "/secret-id")["data"]["secret_id"]
        token = machine("auth/approle/login", body={"role_id": role_id, "secret_id": secret_id})[
            "auth"
        ]["client_token"]
        machine(path, token=token, expected=404)
        for _ in range(2):
            sample = secrets.token_urlsafe(24)
            post(path, data={field: sample})
            if machine(path, token=token)["data"]["data"][field] != sample:
                raise RuntimeError("credential rotation not visible")
        other = "switch-read" if role == "switch-write" else "switch-write"
        machine("netops/data/poc/" + other, token=token, expected=403)
    subprocess.run(["docker", "rm", "-f", probe], check=True, capture_output=True, timeout=15)
    post("auth/token/revoke-self")
    with (WORK / "operator.password").open("x") as handle:
        handle.write(password)
    print("PASS: mTLS required, 3 isolated AppRoles, missing paths, rotation and cross-role denial")


def stop():
    if not (WORK / "disposable").exists():
        raise ValueError("not the generated identity lab")
    compose("--profile", "test", "down", "--volumes", "--remove-orphans")
    shutil.rmtree(WORK)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["up", "test", "down"])
    operation = parser.parse_args().operation
    if operation == "down":
        stop()
        return
    if os.name == "posix":
        os.umask(0o077)
    WORK.mkdir(mode=0o700, parents=True)
    (WORK / "disposable").touch()
    keep = False
    try:
        certificates()
        compose("up", "-d", "vault", "controller", "ui")
        exercise()
        keep = operation == "up"
        if keep:
            print(
                f"Synthetic-only UI: {URL}/ui/ · userpass: operator · password file: lab/generated/identity/operator.password"
            )
    finally:
        if not keep:
            stop()


if __name__ == "__main__":
    main()
