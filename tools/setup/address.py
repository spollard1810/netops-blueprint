"""The name people open the web pages by: `sh setup.sh address NAME [CERTIFICATE KEY]` (docs/server.md)."""

import re
import socket
from pathlib import Path

from .services import FOUNDATION, Stopped, run, save, settings, terminal, web

TLS = FOUNDATION / "tls"


def _openssl(*args, text=None):
    return run("openssl", *args, data=text or "")


def certificate(name, path, key):
    """The files, once they are known to work: right name, right key, still valid."""
    try:
        chain, secret = Path(path).read_text(encoding="utf-8"), Path(key).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as problem:
        raise Stopped(f"Cannot read the certificate or its key as text (PEM): {problem}") from None
    if "ENCRYPTED" in secret:
        raise Stopped("The key has a password. Remove it first: openssl pkey -in KEY -out PLAIN")
    if "does match" not in _openssl("x509", "-noout", "-checkhost", name, text=chain):
        raise Stopped(f"The certificate is not for {name}")
    if _openssl("x509", "-noout", "-pubkey", text=chain) != _openssl("pkey", "-pubout", text=secret):
        raise Stopped("The key does not belong to the certificate")
    if days_left(chain) < 1:
        raise Stopped("The certificate has expired")
    return chain, secret


def days_left(chain):
    from datetime import UTC, datetime

    end = _openssl("x509", "-noout", "-enddate", text=chain).strip().removeprefix("notAfter=")
    return (datetime.strptime(end, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=UTC) - datetime.now(UTC)).days


def expiring():
    """For the health page."""
    if not settings.get("PUBLIC_TLS"):
        return ""
    days = days_left((TLS / "server.crt").read_text(encoding="utf-8"))
    return (
        f"the certificate of the web pages ends in {days} days. With the new one: sh setup.sh address "
        f"{settings.get('PUBLIC_NAME')} CERTIFICATE KEY"
        if days < 21
        else ""
    )


def _kept(name):
    """Whether the company's certificate stays when only a name is given: it does when it is for that name."""
    if not settings.get("PUBLIC_TLS"):
        return False
    chain = (TLS / "server.crt").read_text(encoding="utf-8")
    if "does match" in _openssl("x509", "-noout", "-checkhost", name, text=chain):
        return True
    said = (
        f"The certificate here is not for {name}. Without another one the web pages get one of the platform's own, and every "
        "browser warns until it trusts that"
    )
    if not terminal():
        raise Stopped(f"{said}. Give CERTIFICATE and KEY after the name, or the command in a terminal")
    if input(f"{said}. Go on without? [y/N] ").strip().lower() not in ("y", "yes"):
        raise Stopped("Nothing was changed")
    return False


def set_address(name, path=None, key=None):
    from .install import _start, netbox_objects

    if not re.fullmatch(r"(?=.{4,253}$)[a-z0-9-]+(\.[a-z0-9-]+)+", name) or re.fullmatch(
        r"[\d.]+", name
    ):
        raise Stopped("Give the full name in small letters, for example netops.example.com")
    try:
        found = sorted({row[4][0] for row in socket.getaddrinfo(name, None)})
    except OSError:
        found = []
    here = settings.get("EDGE_LAN_ADDRESS")
    if here and here not in found:
        print(
            f"Note: here, DNS says {name} is {', '.join(found) or 'unknown'}, not {here}.", flush=True
        )
    if path:
        chain, secret = certificate(name, path, key)
        TLS.mkdir(mode=0o755, exist_ok=True)
        # state/foundation keeps other people out; Caddy, without any privilege, must be able to read them.
        TLS.chmod(0o755)
        save(TLS / "server.crt", chain, 0o644)
        save(TLS / "server.key", secret, 0o644)
    own = bool(path) or _kept(name)
    settings.set(
        PUBLIC_NAME=name,
        PUBLIC_TLS="/tls/server.crt /tls/server.key" if own else "",
        GITEA_URL=f"https://{name}:8002/",
        SEMAPHORE_URL=f"https://{name}:8003",
    )
    print("Restarting the web pages under the new name", flush=True)
    _start("up")
    # Caddy reads a renewed certificate only when it starts.
    if path:
        from .services import compose

        compose("restart", "caddy")
    netbox_objects(moved=True)
    print(f"NetBox: {web('netbox')}")
    if settings.get("OKTA_ISSUER"):
        print("Okta knows the old addresses. Send the new sheet: sh setup.sh okta sheet")
