"""Lab only, on the platform host: python -m lab.handover_live

lab-sw2 is handed over to a new owner and comes back: afterwards only the new owner can log in, and nothing of the company is
left. On lab-ios1 the new login does not work (the emulator knows only its own users), so the switch undoes everything by
itself. At the end both have the configuration they started with. About 25 minutes.

The pushes run in a synthetic change window for the lab switches (`change_window`, also used by the other lab pushes).
"""

import os
import re
import secrets
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial

import yaml

from lab import release_review
from tools.setup.services import ROOT, STATE, Jobs, Stopped, Vault

release_review.lab()

SWITCH, ADDRESS, OTHER, OWNER = "lab-sw2", "172.31.0.12", "lab-ios1", "newowner"
KEPT = "flash:netops-lab-before"
WINDOWS = "inventory/intent-windows.yml"
# The serial numbers lab/devices/compose.yaml gives the lab switches: a window naming them authorizes no real switch.
LAB_SERIALS = {
    "lab-core1": "LABCORE00001",
    "lab-sw1": "LABSW1000001",
    "lab-sw2": "LABSW1000002",
    "lab-br1": "LABBR1000001",
    "lab-ios1": "EMU00000001",
}
jobs = Jobs()


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def on_switch(name):
    """`ssh` for this lab switch."""
    return partial(ssh, address=release_review.SWITCHES[name])


def ssh(user, password, *lines, address=ADDRESS):
    """What the switch says to these lines, or None when it refuses the login."""
    with tempfile.TemporaryDirectory() as folder:
        ask = os.path.join(folder, "ask")
        with open(ask, "w") as file:
            file.write('#!/bin/sh\nprintf "%s\\n" "$LAB_PASSWORD"\n')
        os.chmod(ask, 0o700)
        done = subprocess.run(
            [
                *("ssh", "-Tq", "-o", "StrictHostKeyChecking=yes", "-o", "NumberOfPasswordPrompts=1"),
                *("-o", f"UserKnownHostsFile={STATE}/lab/switch_known_hosts"),
                *("-o", "PreferredAuthentications=password,keyboard-interactive", f"{user}@{address}"),
            ],
            input="\n".join(["enable", "terminal length 0", *lines, ""]),
            env=os.environ
            | {"SSH_ASKPASS": ask, "SSH_ASKPASS_REQUIRE": "force", "LAB_PASSWORD": password},
            text=True,
            capture_output=True,
            timeout=180,
        )
    return None if done.returncode == 255 else done.stdout


def _windows():
    """The change windows merged into the settings."""
    return yaml.safe_load(release_review.merged(WINDOWS)) or []


def _merge_windows(rows, title):
    release_review.propose({WINDOWS: yaml.safe_dump(rows)}, title)
    expect(title, _windows() == rows)


@contextmanager
def change_window(*switches, hours):
    """A change window for these lab switches, approved by the lab's reviewer like any setting and closed (`[]`) afterwards. A
    window file that names anything but lab switches is left alone."""
    now = datetime.now(UTC)
    rows = [
        {
            "device": name,
            "serial": LAB_SERIALS[name],
            "owner": "lab",
            "ticket": "CHG-1",
            # Synthetic: each emulated switch fails alone, so the lab may push several in one run.
            "failure_domain": f"synthetic-{name}",
            "stop_owner": "lab",
            "start": (now - timedelta(minutes=5)).isoformat(),
            "end": (now + timedelta(hours=hours)).isoformat(),
        }
        for name in switches
    ]
    if any(LAB_SERIALS.get(row["device"]) != row["serial"] for row in _windows()):
        raise SystemExit(f"FAIL {WINDOWS} names switches that are not the lab's: this is no lab")
    _merge_windows(rows, "Lab: open a change window")
    try:
        yield
    finally:
        _merge_windows([], "Lab: close the change window")


def as_before(switches):
    text = "\n".join(jobs.run("NetOps", "intent plan", switches=switches))
    return '"converged": false' not in text


def digest(text):
    return re.search(r'"sha256": "([0-9a-f]{64})"', text)[1]


def company(config):
    """What the switch still has and a handover takes away, by the platform's own list, not by words of this script."""
    platform = yaml.safe_load((ROOT / "standards/platforms/eos.yml").read_text("utf-8"))
    rules = platform["standard"]["handover"]
    ours = tuple(line.format(user=OWNER).split(" secret ")[0] for line in rules["add"])
    left, head = [], ""
    for line in config.splitlines():
        if line[:1] not in (" ", "!", ""):
            head = line
            if any(re.match(rule, line) for rule in rules["remove"]) and not line.startswith(ours):
                left.append(line)
        elif any(re.match(a, head) and re.match(b, line) for a, b in rules["inside"].items()):
            left.append(f"{head}: {line.strip()}")
    return left


def hand_over():
    admin = (STATE / "lab/lab_admin_password").read_text().strip()
    password = "Lab-" + secrets.token_hex(8)
    store = Vault()
    before = store.get("templates/write")
    expect("both switches are as NetBox says", as_before(f"{SWITCH},{OTHER}"))
    ssh("admin", admin, f"copy running-config {KEPT}")
    store.put("templates/write", **(before | {"handover": password}))
    try:
        chosen = {"switches": SWITCH, "owner": OWNER}
        text = "\n".join(jobs.run("NetOps", "handover plan", **chosen))
        expect("the plan removes the old logins", "no username netops-rw" in text)
        done = "\n".join(jobs.run("NetOps write", "handover", approval=digest(text), **chosen))
        expect("nobody sees the password", password in text + done, False)
        shown = ssh(OWNER, password, "show startup-config") or ""
        expect("the new owner logs in", "hostname lab-sw2" in shown)
        expect("nothing of the company is in the startup configuration", company(shown), [])
        expect("the ports are", shown.count("\ninterface Ethernet") >= 2)
        expect("the old administrator is out", ssh("admin", admin, "show clock"), None)
    finally:
        for user, word in ((OWNER, password), ("admin", admin)):
            ssh(user, word, f"configure replace {KEPT}", "write memory", f"delete {KEPT}")
    expect("the lab switch is back", as_before(SWITCH))

    try:
        chosen = {"switches": OTHER, "owner": OWNER}
        text = "\n".join(jobs.run("NetOps", "handover plan", **chosen))
        try:
            jobs.run("NetOps write", "handover", approval=digest(text), **chosen)
        except Stopped as problem:
            said = " ".join(str(problem).split())
            expect(
                "a new login that does not work: the switch undoes it",
                "Push failed and was rolled back; running equals startup" in said or said[-900:],
            )
        else:
            raise SystemExit("FAIL a login that does not work was accepted")
    finally:
        store.put("templates/write", **(before or {"unused": "x"}))
    expect("the other switch is as before", as_before(OTHER))


def main():
    with change_window(SWITCH, OTHER, hours=2):
        hand_over()
    print("HANDOVER PASSED")


if __name__ == "__main__":
    main()
