"""Lab only: configuration pushes to the five lab switches, on a disposable platform host: python -m lab.push_live

Everything goes the way an engineer's change goes: a NetBox branch, its merge by somebody else, Plan, Push, in a synthetic change
window. The two people are those of lab.release_review. In this order:
  * a switch without a baseline is refused, and the author of a branch cannot merge it; the baselines send nothing
  * one description and one VLAN reach all switches with one push
  * the switch wins: a description somebody typed on a switch stays when something else is pushed and is listed in the plan; one
    that was changed on the switch and in NetBox is refused with both values, until NetBox has the switch's
  * an unsaved change on a switch, and a change typed between Plan and Push, are refused
  * a rejected line is rolled back and stops the switches after it; closing the uplink is refused
  * parts of the standard, proposed and approved in Git, reach a switch with their password
  * a switch that was cut off comes back by itself (lab/cutoff.yml)
At the end, also after a failure, NetBox, the standard and every switch are as they were. The baselines stay merged. About 70
minutes.
"""

import os
import re
import secrets
import subprocess
import tempfile
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import yaml

from lab import release_review
from lab.handover_live import change_window
from tools.setup.services import ROOT, STATE, Jobs, Stopped, Vault, compose, netbox

release_review.lab()

PORTS = {
    "lab-core1": "Ethernet3",
    "lab-sw1": "Ethernet4",
    "lab-sw2": "Ethernet2",
    "lab-br1": "Ethernet2",
    "lab-ios1": "GigabitEthernet1/0/5",
}
EOS, IOS, EVERY = "lab-sw1", "lab-ios1", ",".join(PORTS)
# A second port of these two, where somebody types something by hand.
TYPED = {EOS: "Ethernet2", IOS: "GigabitEthernet1/0/6"}
VID = 777
NTP, TACACS, BY_HAND = (
    "172.31.0.200",
    "172.31.0.201",
    "172.31.0.202",
)  # lab addresses nothing listens on
STANDARD = "standards/contexts/global.yml"
RUN = secrets.token_hex(3)
BOTH = "changed on the switch and in NetBox since both were the same"
UNDONE = "Push failed and was rolled back; running equals startup"
nb, jobs = netbox(), Jobs()
# Alice prepares; her second account cannot approve that, Bob's can.
alice, alice_adm, bob_adm = map(release_review.sign_in, ("lab-alice", "lab-alice-adm", "lab-bob-adm"))
merge = partial(release_review.merge, bob_adm)


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def until(label, test, seconds=600):
    end = time.monotonic() + seconds
    while not test():
        if time.monotonic() > end:
            raise SystemExit(f"FAIL {label}: not within {seconds // 60} minutes")
        time.sleep(5)
    print("ok  ", label, flush=True)


def terminal(switch, *lines):
    """What the switch says to an engineer who types these lines on it. Only a lab switch whose key was recorded."""
    with tempfile.TemporaryDirectory() as folder:
        ask = Path(folder, "ask")
        ask.write_text(f'#!/bin/sh\ncat "{STATE}/lab/lab_admin_password"\n')
        ask.chmod(0o700)
        done = subprocess.run(
            [
                *("ssh", "-Tq", "-o", "StrictHostKeyChecking=yes"),
                *("-o", f"UserKnownHostsFile={STATE}/lab/switch_known_hosts"),
                *("-o", "PreferredAuthentications=password,keyboard-interactive"),
                f"admin@{release_review.SWITCHES[switch]}",
            ],
            input="\n".join(["enable", "terminal length 0", *lines, ""]),
            env=os.environ | {"SSH_ASKPASS": str(ask), "SSH_ASKPASS_REQUIRE": "force"},
            text=True,
            capture_output=True,
            timeout=180,
        )
    if done.returncode == 255:
        raise SystemExit(f"FAIL no SSH session on {switch}: {done.stderr.strip()[-300:]}")
    return done.stdout


def typed(switch, name, line, save=True):
    """Somebody changes one port by hand."""
    keep = ["write memory"] if save else []
    terminal(switch, "configure terminal", f"interface {name}", line, "end", *keep)


def one(path):
    return nb.call("GET", path)["results"][0]


def device(name):
    return one(f"dcim/devices/?name={name}")


def port(switch, name):
    return one(f"dcim/interfaces/?device={switch}&name={name}")


def branch(name, edit):
    """`edit(api)`, done by Alice in a new branch; the branch."""
    made = alice.call("POST", "plugins/branching/branches/", {"name": f"{name}-{RUN}"})
    while made["status"]["value"] != "ready":
        if made["status"]["value"] == "failed":
            raise SystemExit(f"FAIL NetBox could not make the branch {name}: see Operations > Jobs")
        time.sleep(2)
        made = alice.call("GET", f"plugins/branching/branches/{made['id']}/")
    alice.session.headers["X-NetBox-Branch"] = made["schema_id"]
    try:
        edit(alice)
    finally:
        del alice.session.headers["X-NetBox-Branch"]
    return made


def describe(row, text):
    """For `branch`: this port gets another description."""
    return lambda api: api.call("PATCH", f"dcim/interfaces/{row['id']}/", {"description": text})


def plan(switches, **more):
    """(the digest, whether there is nothing to send, the whole output)"""
    text = "\n".join(jobs.run("NetOps", "intent plan", switches=switches, **more))
    return re.search(r'"sha256": "([0-9a-f]{64})"', text)[1], '"converged": false' not in text, text


def refused(what, job, reason, **answers):
    project = "NetOps write" if "approval" in answers else "NetOps"
    try:
        jobs.run(project, job, **answers)
    except Stopped as problem:
        expect(what, bool(re.search(reason, " ".join(str(problem).split()))) or str(problem)[-600:])
    else:
        raise SystemExit(f"FAIL {what}: it was not refused")


def push(switches, **more):
    """Plan and push; the output of both."""
    digest, nothing, text = plan(switches, **more)
    if not nothing:
        text += "\n".join(
            jobs.run("NetOps write", "intent", 2400, switches=switches, approval=digest, **more)
        )
    expect(f"{switches}: as NetBox says, and saved", plan(switches, **more)[1])
    return text


def form(name, **data):
    """Alice presses Run on a NetBox form; its log and output."""
    script = next(
        s for s in alice.call("GET", "extras/scripts/?limit=100")["results"] if s["name"] == name
    )
    made = alice.call("POST", f"extras/scripts/{script['id']}/", {"data": data, "commit": True})
    url = f"core/jobs/{made['result']['id']}/"
    for _ in range(120):
        job = alice.call("GET", url)
        if job["status"]["value"] in ("completed", "errored", "failed"):
            break
        time.sleep(3)
    said = job["data"] or {}
    log = [
        entry["message"] for part in (said.get("tests") or {}).values() for entry in part.get("log", [])
    ]
    log += [entry["message"] for entry in said.get("log") or []]
    return job["status"]["value"], "\n".join(log), said.get("output") or ""


def compared(name):
    """Whether NetBox has compared the switch with its data (job `Changes made on switches`): before that nobody may push."""
    return bool(nb.call("GET", f"plugins/netops/agreed/{device(name)['id']}/")["agreed"])


def baselines():
    """The first day of a switch. Where an earlier run left the mark of a baseline it is taken off again, or there would be
    nothing to do: NetBox lets anybody who may edit devices do that at once, because it only stops pushes."""
    found = [device(name) for name in PORTS]
    for row in found:
        rest = [tag["id"] for tag in row["tags"] if tag["slug"] != "netbox-managed"]
        if len(rest) < len(row["tags"]):
            nb.call("PATCH", f"dcim/devices/{row['id']}/", {"tags": rest})
    refused("a switch without a baseline is refused", "intent plan", "no merged baseline", switches=IOS)
    before = one("core/jobs/?ordering=-created&limit=1")["id"]
    status, log, _ = form("Baseline", device=[row["id"] for row in found])
    expect("NetBox makes the baselines in the background", status == "completed" or log)

    def finished():
        # Not under this name while NetBox prepares the branch (netops_netbox/proposals.py, _provisions).
        rows = nb.call("GET", "core/jobs/?name=Baseline%20of%20switches&ordering=-created&limit=1")
        return [row for row in rows["results"] if row["id"] > before and row["completed"]]

    until("the branch is ready", finished)
    made = finished()[0]
    expect("with all of them", made["status"]["value"] == "completed" or made)
    made = nb.call("GET", f"plugins/branching/branches/{made['object_id']}/")
    print(made["comments"], flush=True)
    try:
        release_review.merge(alice_adm, made)
    except Stopped as problem:
        expect(
            "its author cannot merge it, not even with her second account",
            "somebody else has to merge it" in str(problem) or str(problem),
        )
    else:
        raise SystemExit("FAIL the author merged their own baseline")
    merge(made)
    for switch in PORTS:
        until(f"NetBox has compared {switch}", lambda switch=switch: compared(switch))
    expect("the baselines send nothing", plan(EVERY)[1])


@contextmanager
def everywhere():
    """One push to all of them, for as long as the block runs; then NetBox and the switches go back, also after a failure."""
    before = {switch: port(switch, name) for switch, name in PORTS.items()}
    sites = {name: device(name)["site"]["id"] for name in PORTS}

    def edit(api):
        body = {"vid": VID, "name": "push-test"}
        vlans = {
            site: api.call("POST", "ipam/vlans/", body | {"site": site})["id"]
            for site in sorted(set(sites.values()))
        }
        for switch, row in before.items():
            body = {"description": f"push test {RUN}"}
            if switch == IOS:
                body |= {"mode": "access", "untagged_vlan": vlans[sites[IOS]]}
            api.call("PATCH", f"dcim/interfaces/{row['id']}/", body)

    def undo(api):
        for row in before.values():
            vlan = row["untagged_vlan"]
            body = {
                "description": row["description"],
                "mode": row["mode"]["value"] if row["mode"] else None,
                "untagged_vlan": vlan["id"] if vlan else None,
            }
            api.call("PATCH", f"dcim/interfaces/{row['id']}/", body)
        for vlan in api.call("GET", f"ipam/vlans/?vid={VID}")["results"]:
            api.call("DELETE", f"ipam/vlans/{vlan['id']}/")

    try:
        merge(branch("push", edit))
        push(EVERY)
        for switch, row in before.items():
            now = nb.call("GET", f"dcim/interfaces/{row['id']}/")["description"]
            expect(f"{switch} in NetBox", now, f"push test {RUN}")
        yield
    finally:
        merge(branch("undo", undo))
        push(EVERY)


def the_switch_wins(switch):
    """What an engineer types on `switch` is never taken back, and never overwritten without being asked."""
    name, other = TYPED[switch], port(switch, PORTS[switch])
    row = port(switch, name)
    said, mine, theirs = row["description"], f"typed by hand {RUN}", f"from NetBox {RUN}"

    def shown():
        return terminal(switch, f"show running-config interface {name}")

    try:
        typed(switch, name, f"description {mine}")
        merge(branch(f"other-{switch}", describe(other, f"push test {RUN} again")))
        text = push(switch)
        listed = re.search(rf"{name}: the switch has description {mine}, NetBox [^\"]*", text)
        expect(f"{switch}: a push of something else lists what was typed", bool(listed) or text[-900:])
        expect(f"{switch}: and leaves it on the switch", mine in shown())
        expect("NetBox still says what it said", port(switch, name)["description"], said)

        merge(branch(f"both-{switch}", describe(row, theirs)))
        why = rf"{BOTH}: .*{name}: the switch has description {mine}, NetBox description {theirs}"
        refused(f"{switch}: the same thing changed on both sides", "intent plan", why, switches=switch)
        expect("and what was typed is still there", mine in shown())
        merge(branch(f"taken-{switch}", describe(row, mine)))
        expect("NetBox takes the switch's value: nothing to send", plan(switch)[1])
    except BaseException:
        # No push takes away what was typed, so this has to.
        typed(switch, name, f"description {said}" if said else "no description")
        raise
    finally:
        merge(branch(f"back-{switch}", describe(row, said)))
    push(switch)
    expect(f"{switch}: a change in NetBox after that is sent", mine in shown(), False)


def moved_meanwhile():
    """Between Plan and Push somebody works on the switch."""
    row = port(EOS, PORTS[EOS])
    name, said = TYPED[EOS], port(EOS, TYPED[EOS])["description"]
    merge(branch("stale", describe(row, f"push test {RUN} stale")))
    digest = plan(EOS)[0]
    try:
        typed(EOS, name, "description typed after the plan", save=False)
        why = "running configuration has unsaved changes"
        refused("an unsaved change is refused", "intent", why, switches=EOS, approval=digest)
        terminal(EOS, "write memory")
        why = "moved since the plan; plan again"
        refused("a change after the plan is refused", "intent", why, switches=EOS, approval=digest)
    finally:
        typed(EOS, name, f"description {said}" if said else "no description")
    push(EOS)


def does_not_work():
    """Lines a switch refuses, and changes that are refused before anything is sent."""

    def rename(name):
        def edit(api):
            for vlan in api.call("GET", f"ipam/vlans/?vid={VID}")["results"]:
                api.call("PATCH", f"ipam/vlans/{vlan['id']}/", {"name": name})

        return edit

    merge(branch("rejected", rename("two words")))
    for switch in (EOS, IOS):
        what = f"{switch}: a rejected line is rolled back"
        refused(what, "intent", UNDONE, switches=switch, approval=plan(switch)[0])
    both = f"{EOS},lab-core1"
    what, why = "the switches after a failed one are left alone", "Not touched: lab-core1"
    refused(what, "intent", why, switches=both, approval=plan(both)[0])
    merge(branch("accepted", rename("push-test")))
    expect("nothing of it is left", plan(EVERY)[1])

    path = f"dcim/interfaces/{port(EOS, 'Ethernet1')['id']}/"
    merge(branch("cut", lambda api: api.call("PATCH", path, {"enabled": False})))
    try:
        why = "may be the way to this switch"
        refused("closing the uplink is refused", "intent plan", why, switches=f"{EOS},lab-sw2")
    finally:
        merge(branch("uncut", lambda api: api.call("PATCH", path, {"enabled": True})))


def standard(text, title, needle, there):
    """The company-wide values become `text` the way a colleague changes them: proposed, checked and approved in Git."""
    release_review.propose({STANDARD: text}, title)
    context = "extras/config-contexts/?name=Standard%20-%20global"
    until(f"NetBox has it: {title}", lambda: (needle in str(one(context)["data"])) == there)


def no_lab_servers():
    """Takes the server lines of `parts_of_the_standard` off both switches; those that are not there do no harm."""
    for switch, line in ((EOS, f"no tacacs-server host {TACACS}"), (IOS, "no tacacs server TAC2")):
        lines = (line, f"no ntp server {NTP}", f"no ntp server {BY_HAND}")
        terminal(switch, "configure terminal", *lines, "end", "write memory")


def parts_of_the_standard():
    """An NTP server and a TACACS+ server with its key come to one switch of each kind, and go again."""
    store, key, both = Vault(), "Lab-" + secrets.token_hex(8), f"{EOS},{IOS}"
    shipped = (ROOT / STANDARD).read_text(encoding="utf-8")
    values = yaml.safe_load(shipped)
    # The first two are on the switches already, so only the third is sent: example addresses never are.
    values["ntp"]["servers"] = [*values["ntp"]["servers"], NTP]
    values["aaa"]["tacacs"] = [{"name": "TAC2", "address": TACACS}]
    before = store.get("templates/write")
    standard(yaml.safe_dump(values, sort_keys=False), "Lab: another NTP and TACACS+ server", NTP, True)
    try:
        store.put("templates/write", other="x")
        chosen = {"switches": EOS, "blocks": "aaa"}
        why = "no password stored for tacacs"
        digest = plan(**chosen)[0]
        refused("a password nobody stored stops it", "intent", why, approval=digest, **chosen)
        store.put("templates/write", **(before | {"tacacs": key}))
        text = push(both, blocks="ntp,aaa")
        expect("the first is watched before the second", "Give trouble a minute" in text)
        expect("the new server is among the lines", f"ntp server {NTP}" in text)
        digest, nothing, text = plan(both, blocks="aaa", passwords="again")
        expect("a password can be sent again", (nothing, "<secret tacacs>" in text), (False, True))
        text += "\n".join(
            jobs.run(
                *("NetOps write", "intent"),
                **{"switches": both, "blocks": "aaa", "passwords": "again", "approval": digest},
            )
        )
        expect("nobody ever sees it", key in text, False)
    finally:
        store.put("templates/write", **(before or {"unused": "x"}))
        standard(shipped, "Lab: the shipped standard again", NTP, False)
    for switch in (EOS, IOS):
        terminal(switch, "configure terminal", f"ntp server {BY_HAND}", "end", "write memory")
    text = push(both, blocks="ntp")
    expect("the server that left the standard goes", f"no ntp server {NTP}" in text)
    expect("the one typed on the switch is listed", f"ntp server {BY_HAND}: only on the switch" in text)
    shown = terminal(EOS, "show running-config")
    expect("and stays", (NTP in shown, BY_HAND in shown), (False, True))
    push(both, blocks="ntp", exact="yes")
    gone = BY_HAND not in terminal(EOS, "show running-config")
    expect("exactly the standard: it is gone", gone)


def cut_off():
    """The steps of the push job close the management port of lab-sw2; the switch opens it again (lab/cutoff.yml)."""
    said = compose(  # in a runner container of its own: one that waits for jobs ends with the next job
        *("run", "--rm", "--no-deps", "-T", "--user", "semaphore"),
        *("-v", f"{ROOT}:/src:ro", "-w", "/src"),
        *("-e", "ANSIBLE_PASSWORD", "-e", "KNOWN_HOSTS", "--entrypoint", "ansible-playbook", "runner"),
        *("lab/cutoff.yml", "-i", "172.31.0.12,", "-u", "netops-rw"),
        env={
            "ANSIBLE_PASSWORD": (STATE / "lab/lab_rw_password").read_text().strip(),
            "KNOWN_HOSTS": (STATE / "lab/switch_known_hosts").read_text(),
        },
        check=False,
        timeout=400,
    )
    back = re.search(r"back after [\d.]+ seconds", said)
    expect(
        "a switch that is cut off comes back by itself",
        "failed=0" in said and bool(back) or said[-1500:],
    )
    print("    ", back[0], flush=True)


def main():
    with change_window(*PORTS, hours=4):
        baselines()
        with everywhere():
            for switch in TYPED:
                the_switch_wins(switch)
            moved_meanwhile()
            does_not_work()
        no_lab_servers()
        try:
            parts_of_the_standard()
        finally:
            no_lab_servers()
        cut_off()
    print("PUSH PASSED")


if __name__ == "__main__":
    main()
