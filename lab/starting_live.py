"""Lab only, on the platform host: python -m lab.starting_live

The starting configuration NetBox writes for lab-sw2, given line by line to an Arista in a configuration session that is thrown
away: the switch must accept every line. Changes nothing.
"""

import re

from lab.handover_live import expect, ssh
from tools.setup.services import STATE, netbox


def main():
    nb = netbox()
    device = nb.call("GET", "dcim/devices/?name=lab-sw2")["results"][0]
    template = nb.call("GET", "extras/config-templates/?name=Starting%20configuration")["results"][0]
    values = device["config_context"]["start"] | {"gateway": "172.31.0.1"}
    body = {"config_template_id": template["id"], "for_push": True, "start": values}
    text = nb.call("POST", f"dcim/devices/{device['id']}/render-config/", body)["content"]
    expect(
        "it has the standard and what comes before it",
        "ntp server" in text and "snmp-server user" in text,
    )
    names = set(re.findall(r"<secret ([^>]+)>", text))
    expect("passwords are names", {"local-admin", "snmp-auth", "tacacs"} <= names)
    # The import knows an address, not its network.
    text = re.sub(r"<secret [^>]+>", "Example-12345", text).replace("/32\n", "/24\n")
    admin = (STATE / "lab/lab_admin_password").read_text().strip()
    lines = [line for line in text.splitlines() if not line.startswith("hostname ")]
    # An empty switch has no address yet; this one has it on a loopback.
    session = ("configure session netops-start", "no interface Loopback0")
    said = ssh("admin", admin, *session, *lines, "abort") or "no answer"
    refused = [line for line in said.splitlines() if line.startswith("% ")]
    expect("the switch accepts every line", refused, [])
    expect("and keeps none", "localadmin" in (ssh("admin", admin, "show running-config") or ""), False)
    print("STARTING PASSED")


if __name__ == "__main__":
    main()
