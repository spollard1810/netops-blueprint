"""The switch login for pushes: `sh setup.sh push-login` (docs/intent-push.md).

Tries it on every switch NetBox pushes to (tag netbox-managed) before it is stored, together with the SSH host keys a
person has looked at. Run it again after more switches got a baseline, or with a new password. Changes no switch.
"""

import getpass
import re

from netops.sections import MANAGED, secret

from .services import Stopped, Vault, inside, netbox
from .steps import one_first, ssh_answers


def switches():
    """{name: address} of the switches a push may reach."""
    rows = netbox().call("GET", f"dcim/devices/?tag={MANAGED}&status=active&limit=1000", missing=True)
    found = {}
    for row in (rows or {}).get("results", []):
        if row["primary_ip"]:
            found[row["name"]] = row["primary_ip"]["address"].split("/")[0]
    if not found:
        raise Stopped(
            "NetBox pushes to no switch yet. First import what the switches have today: docs/intent-push.md, Set up, step 6"
        )
    return found


def recorded(addresses):
    """({address: known_hosts lines}, {address: fingerprints}) Oxidized recorded on first contact and has used since."""
    text = inside("oxidized", "cat", "/run/oxidized/home/.ssh/known_hosts")
    lines = {}
    for line in dict.fromkeys(text.splitlines()):
        name = line.split(" ", 1)[0]
        if name in addresses:
            lines.setdefault(name, []).append(line)
    shown = (
        inside("runner", "ssh-keygen", "-lf", "-", data="\n".join(sum(lines.values(), [])) + "\n")
        if lines
        else ""
    )
    prints = {}
    for row in shown.splitlines():
        _, fingerprint, name, kind = row.split()[:4]
        prints.setdefault(name, []).append(f"{kind.strip('()')} {fingerprint}")
    return lines, prints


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
        f"Stored. The next push of a template with {{{{ '{name}' | secret }}}} sends it. To replace the old one on switches "
        "that have it already, tick 'Send passwords again' in Plan push."
    )


REFUSED = "refused the login"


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
    return (
        REFUSED
        if "Permission denied" in said
        else "no usable answer: " + (said.strip()[-80:] or "none")
    )


def main():
    found = switches()
    lines, prints = recorded(set(found.values()))
    if missing := sorted(name for name, address in found.items() if address not in lines):
        raise Stopped(f"No host key recorded yet for {', '.join(missing)}: wait for their first backup")
    print(
        "The switches NetBox may push to, and the host keys they have shown since the first backup:\n"
    )
    for name, address in sorted(found.items()):
        print(f"  {name:<24} {address:<16} {'; '.join(prints[address])}")
    print(
        "\nCompare some of them on the switch itself (Arista: show management ssh hostkey rsa public)."
    )
    if input("Are these your switches? Type yes: ").strip().lower() != "yes":
        raise Stopped("Nothing was stored")
    store = Vault()
    old = store.get("devices/write")
    user = input(f"SSH user for changes [{old.get('username', '')}]: ").strip() or old.get(
        "username", ""
    )
    secret = getpass.getpass("Password" + (" [keep]: " if old else ": ")) or old.get("password", "")
    if not user or not secret:
        raise Stopped("A user and a password are needed")
    if user == store.get("devices/read").get("username"):
        raise Stopped(
            "This is the read-only login. Use another account for changes, so that plans can never change a switch"
        )

    def attempt(item):
        return item[0], problem(item[1], user, secret, "\n".join(lines[item[1]]))

    names = sorted(found.items())
    tried = one_first(attempt, names, lambda row: row[1] == REFUSED)
    results = [
        row or (name, "not tried, the others refused the login")
        for row, (name, _) in zip(tried, names, strict=True)
    ]
    wrong = {name: why for name, why in results if why}
    for name in sorted(found):
        print(f"  {'WRONG' if name in wrong else 'ok   '} {name} {wrong.get(name, '')}")
    if len(wrong) == len(found):
        raise Stopped("No switch accepts this login for changes. Nothing was stored")
    known = "\n".join(line for address in sorted(lines) for line in lines[address]) + "\n"
    store.put("devices/write", username=user, password=secret, known_hosts=known)
    if read := store.get("devices/read"):
        store.put("devices/read", **(read | {"known_hosts": known}))
    print("\nStored. Plan push and Push on a switch's page in NetBox work now.")
    if wrong:
        print("The switches marked WRONG refuse pushes until they accept it.")
