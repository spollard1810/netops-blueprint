"""`sh setup.sh starting-config NAME`: the starting configuration of a new switch with its passwords (docs/new-switch.md).

NetBox renders it (standards/start.j2); the passwords come from OpenBao, stored before with `template-password`. It is printed
and kept nowhere.
"""

from netops.sections import SECRET

from .services import Stopped, Vault, netbox

TEMPLATE = "Starting configuration"


def filled(text, stored):
    """`text` with every <secret NAME> replaced."""
    names = sorted(set(SECRET.findall(text)))
    if missing := [name for name in names if not stored.get(name)]:
        commands = "\n".join(f"  sh setup.sh template-password {name}" for name in missing)
        raise Stopped(f"These passwords are not stored yet:\n{commands}")
    return SECRET.sub(lambda found: stored[found[1]], text)


def main(name):
    nb = netbox()
    devices = nb.call("GET", f"dcim/devices/?name={name}")["results"]
    templates = nb.call("GET", "extras/config-templates/?name=Starting%20configuration")["results"]
    if not devices:
        raise Stopped(f"NetBox has no device {name}")
    if not templates:
        raise Stopped("NetBox does not have the template yet: sh setup.sh apply")
    if not devices[0]["primary_ip4"]:
        raise Stopped(f"Give {name} its management address in NetBox first (primary IPv4)")
    if devices[0]["primary_ip4"]["address"].endswith("/32"):
        raise Stopped(
            f"The address of {name} has no network: enter it with its mask in NetBox, for example /24"
        )
    body = {"config_template_id": templates[0]["id"], "for_push": True}
    text = nb.call("POST", f"dcim/devices/{devices[0]['id']}/render-config/", body)["content"]
    print(filled(text, Vault().get("templates/write")))
