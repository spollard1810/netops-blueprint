"""Lab only, in a disposable guest: python -m lab.base_live, after lab.push_live (lab-sw1 needs its baseline)

What people do by hand reaches NetBox, and the forms do what they say:
  * somebody changes a port description on lab-sw1 in the CLI: the switch reports it by syslog, which alone starts the backup.
    NetBox lists it as changed on the switch; what NetBox says and what the switch has stay as they are
  * the job `hardware` puts back a serial number and firmware that are missing
  * New template opens a proposal; Check templates shows its effect before the merge
At the end everything is as before. About ten minutes.
"""

import json
import subprocess
import time
from contextlib import contextmanager

from lab.push_live import compared, device, expect, form, jobs, nb, port, terminal, typed, until
from tools.setup.services import compose, gitea, inside

SWITCH, PORT = "lab-sw1", "Ethernet4"
BRANCH = "template-eos-live_check"


@contextmanager
def reporting():
    """The switch reports its changes while the block runs. Lab switches reach only their own network, so the receiver joins it
    for that time."""
    box = compose("ps", "-q", "syslog").strip()
    network = ("docker", "network")
    subprocess.run([*network, "connect", "netops-mgmt", box], check=False, capture_output=True)
    look = '{{(index .NetworkSettings.Networks "netops-mgmt").IPAddress}}'
    done = subprocess.run(
        ["docker", "inspect", box, "--format", look], check=True, capture_output=True, text=True
    )
    receiver = f"logging host {done.stdout.strip()} 5141"
    try:
        terminal(SWITCH, "configure terminal", receiver, "end", "write memory")
        # This change is reported as well, and its backup comes a minute later; that must not be taken for the next one.
        time.sleep(120)
        yield
    finally:
        terminal(SWITCH, "configure terminal", f"no {receiver}", "end", "write memory")
        subprocess.run([*network, "disconnect", "netops-mgmt", box], check=True)


def known():
    """(the description NetBox last saw on the port, its differences that somebody made on the switch)"""
    code = (
        "import json; from netops_netbox.models import SwitchPorts as S; "
        f"row = S.objects.get(device__name='{SWITCH}'); "
        f"mine = [n for n in row.differences if n['on'] == 'interface {PORT}' and n['state'] == 'switch']; "
        f"print('KNOWN', json.dumps([row.seen['ports']['{PORT}']['description'], mine]))"
    )
    manage = ("/opt/netbox/venv/bin/python", "/opt/netbox/netbox/manage.py", "shell", "-c", code)
    return json.loads(inside("netbox", *manage).split("KNOWN ")[-1].splitlines()[0])


def follows():
    expect(f"{SWITCH} has a baseline (lab.push_live)", compared(SWITCH))
    before, said = port(SWITCH, PORT)["description"], f"description typed by hand {time.time():.0f}"
    original, listed = known()
    expect("nothing on the port was changed by hand before", listed, [])
    with reporting():
        try:
            typed(SWITCH, PORT, said)
            until("NetBox lists what was typed", lambda: known()[1], 900)
            expect("with its words", [note["switch"] for note in known()[1]], [[said]])
            expect("what NetBox says is unchanged", port(SWITCH, PORT)["description"], before)
            shown = terminal(SWITCH, f"show running-config interfaces {PORT}")
            expect("and what the switch has too", said in shown)
        finally:
            typed(SWITCH, PORT, f"description {original}" if original else "no description")
        until("back on the switch: nothing is listed", lambda: known() == [original, []], 900)


def details():
    row = device(SWITCH)
    path, version = f"dcim/devices/{row['id']}/", row["custom_fields"]["firmware"]
    nb.call("PATCH", path, {"serial": "", "custom_fields": {"firmware": None}})
    try:
        jobs.run("NetOps automatic", "hardware")
        now = device(SWITCH)
        expect("the serial number is back", now["serial"], row["serial"])
        expect("and the firmware", bool(now["custom_fields"]["firmware"]))
    except BaseException:
        nb.call("PATCH", path, {"serial": row["serial"], "custom_fields": {"firmware": version}})
        raise


def templates():
    api, repo = gitea(), "/repos/network/settings"
    api.call("DELETE", f"{repo}/branches/{BRANCH}", missing=True)
    answers = {
        "device": device(SWITCH)["id"],
        "lines": "spanning-tree mode",
        "block": "live_check",
        "rule": "same",
    }
    try:
        status, log, output = form("NewTemplate", **answers)
        expect(
            "New template made a proposal",
            (status, "/network/settings/pulls/" in log),
            ("completed", True),
        )
        print(output, flush=True)
        status, log, _ = form("NewTemplate", **answers)
        expect("a second one with that name is refused with the reason", "already is a proposal" in log)
        # The checks fetch new proposals once a minute.
        until(
            "Check templates knows the proposal",
            lambda: "eos/live_check" in form("CheckTemplates", branch=BRANCH)[1],
        )
        status, log, output = form("CheckTemplates")
        expect(
            "and the standard as it is does not", (status, "live_check" in log), ("completed", False)
        )
        status, log, output = form("CheckTemplates", branch="no-such-branch")
        expect("a branch that does not exist is named", "there is no branch no-such-branch" in log)
        pulls = api.call("GET", f"{repo}/pulls?state=open&limit=50")
        expect("one open proposal", len([p for p in pulls if p["head"]["ref"] == BRANCH]), 1)
    finally:
        api.call("DELETE", f"{repo}/branches/{BRANCH}", missing=True)


def main():
    follows()
    details()
    templates()
    print("BASE PASSED")


if __name__ == "__main__":
    main()
