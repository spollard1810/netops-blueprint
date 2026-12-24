"""Lab only, on the platform host: python -m lab.handover_live

lab-sw2 is handed over to a new owner and comes back: afterwards only the new owner can log in, and nothing of the company is
left. On lab-ios1 the new login does not work (the emulator knows only its own users), so the switch undoes everything by
itself. At the end both have the configuration they started with. About fifteen minutes.
"""

import os
import re
import secrets
import subprocess
import tempfile

from tools.setup.services import STATE, Jobs, Stopped, Vault

SWITCH, ADDRESS, OTHER, OWNER = "lab-sw2", "172.31.0.12", "lab-ios1", "newowner"
KEPT = "flash:netops-lab-before"
jobs = Jobs()


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def ssh(user, password, *lines):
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
                *("-o", "PreferredAuthentications=password,keyboard-interactive", f"{user}@{ADDRESS}"),
            ],
            input="\n".join(["enable", "terminal length 0", *lines, ""]),
            env=os.environ
            | {"SSH_ASKPASS": ask, "SSH_ASKPASS_REQUIRE": "force", "LAB_PASSWORD": password},
            text=True,
            capture_output=True,
            timeout=180,
        )
    return None if done.returncode == 255 else done.stdout


def as_before(switches):
    text = "\n".join(jobs.run("NetOps", "intent plan", switches=switches))
    return '"converged": false' not in text


def digest(text):
    return re.search(r'"sha256": "([0-9a-f]{64})"', text)[1]


def main():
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
        left = [
            word
            for word in ("netops", "username admin", "tacacs", "snmp-server", "ntp server", "banner")
            if any(word in line and not line.startswith("no ") for line in shown.splitlines())
        ]
        expect("nothing of the company is left, also after a restart", left, [])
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
    print("HANDOVER PASSED")


if __name__ == "__main__":
    main()
