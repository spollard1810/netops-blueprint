"""One-time plumbing for Plan / Push from NetBox (automation/push-setup.sh). Safe to run again; each run issues a
new token and revokes the old ones.

  1. Semaphore service account `netbox` (automation/access.yml `services`), created if missing with a random
     password nobody keeps (each run sets a new one only to sign in and issue the token)
  2. one API token for it, written to state/netbox-secrets/semaphore-token (NetBox's compose secret
     netbox_semaphore_token, read on every Plan / Push, so no restart is needed)
Project membership is not set here: gitops/semaphore/access.tf assigns it (automation/semaphore-objects.sh).
Uses the Semaphore admin token in state/foundation/admin/semaphore-token on http://127.0.0.1:3001. Stdlib only.
"""

import json
import secrets
import sys
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "netbox"
SEMAPHORE = "http://127.0.0.1:3001/api"
TOKEN_FILE = ROOT / "state" / "netbox-secrets" / "semaphore-token"


def call(opener, method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        SEMAPHORE + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers=headers,
    )
    try:
        with opener.open(request, timeout=30) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raise SystemExit(f"Semaphore {method} {path}: HTTP {error.code}") from None


def main():
    admin = (
        (ROOT / "state" / "foundation" / "admin" / "semaphore-token")
        .read_text(encoding="utf-8")
        .strip()
    )
    plain = urllib.request.build_opener()
    password = secrets.token_urlsafe(32)
    user = next(
        (u for u in call(plain, "GET", "/users", token=admin) if u["username"] == ACCOUNT), None
    )
    if user is None:
        user = call(
            plain,
            "POST",
            "/users",
            {
                "username": ACCOUNT,
                "name": "NetBox (Plan / Push buttons)",
                "email": "netbox@netops.internal",
                "password": password,
                "admin": False,
                "alert": False,
            },
            token=admin,
        )
        print(f"Semaphore account {ACCOUNT} created")
    else:
        call(plain, "POST", f"/users/{user['id']}/password", {"password": password}, token=admin)
    session = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    call(session, "POST", "/auth/login", {"auth": ACCOUNT, "password": password})
    for old in call(session, "GET", "/user/tokens") or []:
        call(session, "DELETE", f"/user/tokens/{old['id']}")
    token = call(session, "POST", "/user/tokens")["id"]
    TOKEN_FILE.parent.mkdir(mode=0o700, exist_ok=True)
    # Rewrite in place: the compose secret is a bind mount of this file, so it must keep its inode.
    with open(TOKEN_FILE, "r+" if TOKEN_FILE.exists() else "w", encoding="utf-8") as out:
        out.seek(0)
        out.write(token)
        out.truncate()
    TOKEN_FILE.chmod(0o644)
    print(f"New token for {ACCOUNT} in {TOKEN_FILE.relative_to(ROOT)}; older tokens revoked")
    print("Membership: sh automation/semaphore-objects.sh plan (gitops/semaphore/access.tf)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
