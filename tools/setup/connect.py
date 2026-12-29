"""`sh setup.sh connect-config KIND [VRF]`: the lines that let this platform read a switch in use, with their passwords.

NetBox renders them (standards/connect.j2), as on its page "Connect a switch". The two SNMP passwords are in OpenBao
(templates/write), where the starting configuration of a new switch has them from too. Printed and kept nowhere; a person
pastes them. The SSH login is not part of it: it exists on the TACACS+ server or on the switch.
"""

import json
import secrets
import string

from netops import sections

from .services import STATE, Stopped, Vault, netbox, settings
from .starting import filled

TEMPLATE = "Connect a switch"
PASSWORDS = ("snmp-auth", "snmp-priv")


def password():
    """What every kind of switch takes: 24 letters and digits, a letter first, all three sorts."""
    signs = string.ascii_letters + string.digits
    while True:
        made = secrets.choice(string.ascii_letters) + "".join(secrets.choice(signs) for _ in range(23))
        if all(any(test(sign) for sign in made) for test in (str.islower, str.isupper, str.isdigit)):
            return made


def store(given):
    """Keep the SNMP passwords; one that is not `given` stays, and is made if there is none."""
    vault = Vault()
    kept = vault.get("templates/write")
    wanted = {name: given.get(name) or kept.get(name) or password() for name in PASSWORDS}
    if any(kept.get(name) != value for name, value in wanted.items()):
        vault.put("templates/write", **(kept | wanted))
    return wanted


def lines(kind, vrf="", server="", user=sections.CONNECT_USER):
    """{part: text}, passwords by name (netops.sections.connect)."""
    nb = netbox()
    found = nb.call("GET", "extras/config-templates/?name=Connect%20a%20switch")["results"]
    if not found:
        raise Stopped("NetBox does not have the template yet: sh setup.sh apply")
    path = f"extras/config-templates/{found[0]['id']}/render/"
    return sections.connect(
        lambda about: nb.call("POST", path, about)["content"],
        kind,
        server or settings.get("EDGE_LAN_ADDRESS"),
        vrf,
        user,
    )


def main(kind, vrf=""):
    progress = STATE / "onboarding.json"
    answers = json.loads(progress.read_text("utf-8"))["answers"] if progress.exists() else {}
    try:
        parts = lines(kind, vrf, answers.get("connect", {}).get("server", ""))
    except ValueError as problem:
        raise Stopped(str(problem)) from None
    add = filled(parts["add"], Vault().get("templates/write"))
    for title, text in (
        ("Know before", parts["note"]),
        ("Look first at what the switch has", parts["look"]),
        ("Paste this", add),
        ("Then look at this, and save when it is right", parts["check"]),
        ("To take the lines away again", parts["remove"]),
    ):
        print(f"! --- {title}\n{text}")
