"""The switch login for pushes: `sh setup.sh push-login [FILE]` (docs/intent-push.md).

Tries it on the switches NetBox pushes to (tag netbox-managed) whose SSH host key is verified, and stores it with the
keys of those that accept it. Verified is a key stored before (by this or `openbao.sh known-hosts`), or one whose
fingerprint is in FILE, which a person wrote from what each switch itself shows. A key Oxidized recorded on first contact
is never enough on its own. Run it again for more switches, or with a new password. Changes no switch.
"""

import base64
import getpass
import hashlib
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from netops.netbox import every
from netops.sections import MANAGED, secret

from .services import Stopped, Vault, inside, netbox
from .steps import REFUSED, one_first, refused, ssh_answers


def switches():
    """{name: address} of the switches a push may reach."""
    http = netbox()

    def api(method, path, params):
        return http.call(method, f"{path}/?{urlencode(params)}")

    rows = every(SimpleNamespace(api=api), "dcim/devices", tag=MANAGED, status="active")
    found = {r["name"]: r["primary_ip"]["address"].split("/")[0] for r in rows if r["primary_ip"]}
    if not found:
        raise Stopped(
            "NetBox pushes to no switch yet. First import what the switches have today: docs/intent-push.md, Set up, step 1"
        )
    return found


FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")


def verified(path):
    """{switch: {fingerprints}} of a file of "NAME SHA256:..." lines; a switch may have one line per key type."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise Stopped(f"{path} cannot be read. Nothing was stored") from None
    found = {}
    for number, row in enumerate(text.splitlines(), 1):
        row = row.strip()
        if not row or row.startswith("#"):
            continue
        parts = row.rsplit(None, 1)
        if len(parts) != 2 or not FINGERPRINT.fullmatch(parts[1]):
            raise Stopped(f"{path}, line {number}: write NAME SHA256:... Nothing was stored")
        found.setdefault(parts[0], set()).add(parts[1])
    if not found:
        raise Stopped(f"{path} holds no fingerprint. Nothing was stored")
    return found


def fingerprint(line):
    """The SHA-256 fingerprint of a known_hosts line as `ssh-keygen -l` shows it; "" for a comment or marker."""
    fields = line.split()
    if len(fields) < 3 or fields[0].startswith(("#", "@")):
        return ""
    try:
        key = base64.b64decode(fields[2], validate=True)
    except ValueError:
        return ""
    return "SHA256:" + base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip("=")


def by_address(text):
    """{address: its lines in this known_hosts text}"""
    found = {}
    for line in dict.fromkeys(text.splitlines()):
        if fingerprint(line):
            for address in line.split()[0].split(","):
                found.setdefault(address, []).append(line)
    return found


def scope(found, expected, trusted, seen):
    """({name: known_hosts lines}, {name: why it is left out}, {addresses whose trusted keys are replaced}).

    `found`: {name: address}, `expected`: verified(), `trusted` and `seen`: by_address() of the stored and of the
    recorded keys. Trusted keys are replaced only when none of them, but another key, has the verified fingerprint.
    """
    keys, excluded, replaced = {}, {}, set()
    for name, address in found.items():
        old = trusted.get(address, [])
        if name not in expected:
            if old:
                keys[name] = old
            else:
                excluded[name] = "no verified fingerprint"
            continue
        matching = [
            address + " " + " ".join(line.split()[1:3])
            for line in dict.fromkeys(old + seen.get(address, []))
            if fingerprint(line) in expected[name]
        ]
        if not matching:
            excluded[name] = "no key known here has the verified fingerprint"
        elif set(matching) & set(old):
            keys[name] = list(dict.fromkeys(old + matching))
        else:
            keys[name] = matching
            if old:
                replaced.add(address)
    return keys, excluded, replaced


def merged(known, added, replaced):
    """The known_hosts text `known` with the lines `added`; other keys stay, except those of replaced addresses."""
    kept = [
        line
        for line in known.splitlines()
        if line.strip() and not line.startswith("#") and replaced.isdisjoint(line.split()[0].split(","))
    ]
    return "\n".join(dict.fromkeys(kept + added)) + "\n"


def template_password(name):
    """`sh setup.sh template-password NAME`: a password the standard's templates name (docs/intent-push.md, Passwords)."""
    try:
        secret(name)
    except ValueError as problem:
        raise Stopped(str(problem)) from None
    value = getpass.getpass(f"Password {name}: ")
    if not re.fullmatch(r"[\x21-\x3e\x40-\x7e]{1,128}", value):
        raise Stopped(
            "A switch takes 1 to 128 letters, digits and signs, without spaces, ? and accents"
        )
    if value != getpass.getpass("The same again: "):
        raise Stopped("The two passwords differ. Nothing was stored")
    store = Vault()
    store.put("templates/write", **(store.get("templates/write") | {name: value}))
    print(
        f"Stored. A push sends it with every line that has {{{{ '{name}' | secret }}}} and is new on the switch. A switch that "
        "has a password there keeps it.\n"
        "'Send passwords again' in Plan push replaces whatever the switch has there, also what somebody typed on it "
        "since: it shows its passwords scrambled, so no plan can say which. One switch first, and look whether you can "
        "still sign in before you take the next."
    )


def problem(address, user, secret, known):
    """What keeps this login from changing the switch, or ""."""
    answers, said = ssh_answers(address, user, secret, ("show privilege",), known)
    level = re.search(r"privilege level is (\d+)", answers.get("show privilege", ""))
    if level:
        return "" if level[1] == "15" else f"has privilege {level[1]}, a push needs 15"
    if "REMOTE HOST IDENTIFICATION HAS CHANGED" in said:
        return (
            "shows another host key than before: was it replaced? targets forget (docs/connectors.md)"
        )
    if refused(answers, said):
        return REFUSED
    return "no usable answer: " + (said.strip()[-80:] or "none")


def _accepts(why):
    """For one_first: a switch where the login has another privilege took the password, too. Whether a refusal is about the
    password or only about this switch, a person knows."""
    if why == REFUSED:
        print("  It refused the login. A wrong password on many switches can lock the account.")
        return (
            None
            if input("Try the next switch with the same login? [y/N]: ").strip() in ("y", "Y")
            else False
        )
    return True if not why or why.startswith("has privilege") else None


def main(path=None):
    expected = verified(path) if path else {}
    found = switches()
    store = Vault()
    old, read = store.get("devices/write"), store.get("devices/read")
    trusted = by_address(old.get("known_hosts", ""))
    # What Oxidized knows, also from first contact: only ever compared with the verified fingerprints.
    seen = (
        by_address(
            read.get("known_hosts", "")
            + "\n"
            + inside("oxidized", "cat", "/run/oxidized/home/.ssh/known_hosts")
        )
        if expected
        else {}
    )
    keys, excluded, replaced = scope(found, expected, trusted, seen)
    for name in sorted(excluded):
        print(f"  LEFT OUT {name}: {excluded[name]}")
    if unknown := sorted(expected.keys() - found.keys()):
        print(f"Ignored, NetBox pushes to no switch of this name: {', '.join(unknown)}")
    if not keys:
        raise Stopped(
            "No switch has a verified host key: docs/intent-push.md, Set up, step 2. Nothing was stored"
        )
    print(
        f"{len(keys)} of {len(found)} switches have a verified host key; the login is tried on those."
    )
    user = input(f"SSH user for changes [{old.get('username', '')}]: ").strip() or old.get(
        "username", ""
    )
    password = getpass.getpass("Password" + (" [keep]: " if old else ": ")) or old.get("password", "")
    if not user or not password:
        raise Stopped("A user and a password are needed")
    if user == read.get("username"):
        raise Stopped(
            "This is the read-only login. Use another account for changes, so that plans can never change a switch"
        )

    def attempt(name):
        print(f"  trying {name}", flush=True)
        return problem(found[name], user, password, "\n".join(keys[name]))

    names = sorted(keys)
    tried = one_first(attempt, names, _accepts)
    results = {
        name: "not tried, another one refused the login" if why is None else why
        for name, why in zip(names, tried, strict=True)
    }
    for name, why in results.items():
        print(f"  {'WRONG' if why else 'ok   '} {name} {why}")
    works = [name for name, why in results.items() if not why]
    if not works:
        raise Stopped("No switch accepts this login for changes. Nothing was stored")
    added = [line for name in works for line in keys[name]]
    replaced &= {found[name] for name in works}
    known = merged(old.get("known_hosts", ""), added, replaced)
    store.put("devices/write", username=user, password=password, known_hosts=known)
    if read:
        known = merged(read.get("known_hosts", ""), added, replaced)
        store.put("devices/read", **(read | {"known_hosts": known}))
    print("\nStored. Plan push on a switch's page in NetBox works now, and Push from its output.")
    if len(works) < len(found):
        print("No key was added for the switches marked WRONG or LEFT OUT.")
