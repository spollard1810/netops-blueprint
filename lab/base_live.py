"""Lab only, on the platform host: python -m lab.base_live

What people do by hand reaches NetBox, and the forms do what they say:
  * somebody changes a port description on lab-sw1 in the CLI: the switch reports it by syslog, which alone starts the backup;
    NetBox has it, with who and when, and a push has nothing to undo
  * the job `hardware` puts back a serial number and firmware that are missing
  * New template opens a proposal; Check templates shows its effect before the merge
At the end everything is as before. About ten minutes.
"""

import os
import subprocess
import tempfile
import time

from tools.setup.services import STATE, Jobs, compose, gitea, inside, netbox

SWITCH, ADDRESS, PORT = "lab-sw1", "172.31.0.11", "Ethernet4"
BRANCH = "template-eos-live_check"
nb, jobs = netbox(), Jobs()


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def one(path):
    return nb.call("GET", path)["results"][0]


def device():
    return one(f"dcim/devices/?name={SWITCH}")


def port():
    return one(f"dcim/interfaces/?device={SWITCH}&name={PORT}")


def typed(*lines):
    """What an engineer types on the switch."""
    with tempfile.TemporaryDirectory() as folder:
        ask = os.path.join(folder, "ask")
        with open(ask, "w") as file:
            file.write(f'#!/bin/sh\ncat "{STATE}/lab/lab_admin_password"\n')
        os.chmod(ask, 0o700)
        subprocess.run(
            [
                *("ssh", "-Tq", "-o", "StrictHostKeyChecking=yes"),
                *("-o", f"UserKnownHostsFile={STATE}/lab/switch_known_hosts"),
                *("-o", "PreferredAuthentications=password,keyboard-interactive", f"admin@{ADDRESS}"),
            ],
            input="\n".join(["enable", "configure", *lines, "end", "write memory", ""]),
            env=os.environ | {"SSH_ASKPASS": ask, "SSH_ASKPASS_REQUIRE": "force"},
            text=True,
            check=True,
            capture_output=True,
        )


def reporting():
    """Have the switch report its changes; returns the lines that end that. Lab switches reach only their own network, so the
    receiver joins it for the time of the test."""
    box = compose("ps", "-q", "syslog").strip()
    network = ("docker", "network")
    subprocess.run([*network, "connect", "netops-mgmt", box], check=False, capture_output=True)
    look = '{{(index .NetworkSettings.Networks "netops-mgmt").IPAddress}}'
    done = subprocess.run(
        ["docker", "inspect", box, "--format", look], check=True, capture_output=True, text=True
    )
    receiver = f"logging host {done.stdout.strip()} 5141"
    typed(receiver)
    time.sleep(60)  # this change is reported as well; its backup must not be taken for the next one

    def end():
        typed(f"no {receiver}")
        subprocess.run([*network, "disconnect", "netops-mgmt", box], check=True)

    return end


def wait(label, test, limit=900):
    start = time.monotonic()
    while not test():
        if time.monotonic() - start > limit:
            raise SystemExit(f"FAIL {label}: not after {limit // 60} minutes")
        time.sleep(10)
    print(f"ok   {label} ({(time.monotonic() - start) / 60:.0f} min)", flush=True)


def form(name, **data):
    """Press Run on a NetBox form; its log and output."""
    script = next(
        s for s in nb.call("GET", "extras/scripts/?limit=100")["results"] if s["name"] == name
    )
    made = nb.call("POST", f"extras/scripts/{script['id']}/", {"data": data, "commit": True})
    url = f"core/jobs/{made['result']['id']}/"
    for _ in range(120):
        job = nb.call("GET", url)
        if job["status"]["value"] in ("completed", "errored", "failed"):
            break
        time.sleep(3)
    said = job["data"] or {}
    log = [
        entry["message"] for part in (said.get("tests") or {}).values() for entry in part.get("log", [])
    ]
    log += [entry["message"] for entry in said.get("log") or []]
    return job["status"]["value"], "\n".join(log), said.get("output") or ""


def follows():
    before = port()["description"]
    if not one(f"dcim/interfaces/?device={SWITCH}&name=Ethernet1"):
        raise SystemExit("no ports")
    wait("NetBox has looked at every switch once", lambda: seen() >= 5)
    end = reporting()
    try:
        typed(f"interface {PORT}", "description typed by hand")
        wait(
            "a description typed on the switch is in NetBox",
            lambda: port()["description"] == "typed by hand",
        )
        log = nb.call(
            "GET", f"core/object-changes/?changed_object_id={port()['id']}&user_name=switch-sync"
        )
        expect("the change log names it", log["count"] >= 1)
        text = "\n".join(jobs.run("NetOps", "intent plan", switches=SWITCH))
        expect("a push would not undo it", '"converged": true' in text)
    finally:
        typed(f"interface {PORT}", f"description {before}" if before else "no description")
    try:
        wait("and back again", lambda: port()["description"] == before)
    finally:
        end()


def seen():
    code = "from netops_netbox.models import SwitchPorts as S; print('N', S.objects.exclude(digest='').count())"
    text = inside(
        *("netbox", "/opt/netbox/venv/bin/python", "/opt/netbox/netbox/manage.py", "shell", "-c", code)
    )
    return int(text.split("N ")[-1].split()[0])


def details():
    row = device()
    nb.call("PATCH", f"dcim/devices/{row['id']}/", {"serial": "", "custom_fields": {"firmware": None}})
    jobs.run("NetOps automatic", "hardware")
    now = device()
    expect("the serial number is back", now["serial"], row["serial"])
    expect("and the firmware", bool(now["custom_fields"]["firmware"]))


def templates():
    api, repo = gitea(), "/repos/network/blueprint"
    api.call("DELETE", f"{repo}/branches/{BRANCH}", missing=True)
    answers = {
        "device": device()["id"],
        "lines": "spanning-tree mode",
        "block": "live_check",
        "rule": "same",
    }
    status, log, output = form("NewTemplate", **answers)
    expect(
        "New template made a proposal",
        (status, "/network/blueprint/pulls/" in log),
        ("completed", True),
    )
    print(output, flush=True)
    status, log, _ = form("NewTemplate", **answers)
    expect("a second one with that name is refused with the reason", "already has a proposal" in log)
    status, log, output = form("CheckTemplates", branch=BRANCH)
    expect("Check templates knows the proposal", "eos/live_check" in log)
    status, log, output = form("CheckTemplates")
    expect("and the standard as it is does not", (status, "live_check" in log), ("completed", False))
    status, log, output = form("CheckTemplates", branch="no-such-branch")
    expect("a branch that does not exist is named", "there is no branch no-such-branch" in log)
    pulls = api.call("GET", f"{repo}/pulls?state=open&limit=50")
    expect("one open proposal", len([p for p in pulls if p["head"]["ref"] == BRANCH]), 1)
    api.call("DELETE", f"{repo}/branches/{BRANCH}")


if __name__ == "__main__":
    follows()
    details()
    templates()
    print("BASE PASSED")
