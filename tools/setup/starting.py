"""`sh setup.sh starting-config NAME`: the starting configuration of a new switch with its passwords (docs/new-switch.md).

NetBox renders it (standards/start.j2); the passwords come from OpenBao, stored before with `template-password`. It is printed
and kept nowhere. Only for an empty switch: pasted into one that is in use it puts back what people changed there.
"""

from netops.sections import SECRET, example_lines, not_empty

from .services import Stopped, Vault, inside, netbox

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
    device = devices[0]
    backups = inside("oxidized", "ls", "/var/lib/oxidized/archive-state").split()
    tags = {tag["slug"] for tag in device["tags"]}
    # NetBox finds the name in any case; a switch that is backed up has it in small letters (netops_inventory.listing).
    archived = f"{device['name'].lower()}.json" in backups
    if why := not_empty(device["status"]["value"], tags, archived):
        raise Stopped(
            f"No starting configuration for {name}: {why}. The last configuration of a switch is in the archive: "
            "docs/server.md, Read an archived configuration"
        )
    if not device["primary_ip4"]:
        raise Stopped(f"Give {name} its management address in NetBox first (primary IPv4)")
    if device["primary_ip4"]["address"].endswith("/32"):
        raise Stopped(
            f"The address of {name} has no network: enter it with its mask in NetBox, for example /24"
        )
    body = {"config_template_id": templates[0]["id"], "for_push": True}
    text = nb.call("POST", f"dcim/devices/{device['id']}/render-config/", body)["content"]
    if lines := example_lines(text):
        raise Stopped(
            "The standard still has values from its examples. Put yours into standards/contexts first (docs/new-switch.md):\n  "
            + "\n  ".join(lines)
        )
    print(filled(text, Vault().get("templates/write")))
