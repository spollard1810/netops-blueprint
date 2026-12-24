"""Lab only: configuration pushes to the five lab switches, from the platform host: python -m lab.push_live

Everything goes the way an engineer's change goes: a NetBox branch, its merge, Plan, Push. It changes one port description
and adds one VLAN on all switches with one push, puts a port of lab-ios1 into it, then shows that a rejected line is rolled
back and stops the switches after it, that dangerous changes are refused, that parts of the standard reach a switch with
their password, and that a switch which was cut off comes back by itself. At the end every switch has the configuration it
started with, and lab-sw1 and lab-ios1 a TACACS+ key. About 25 minutes.
"""

import re
import secrets
import subprocess
import time

from tools.setup.services import ROOT, STATE, Jobs, Stopped, Vault, inside, netbox

SWITCHES = {
    "lab-core1": "Ethernet3",
    "lab-sw1": "Ethernet4",
    "lab-sw2": "Ethernet2",
    "lab-br1": "Ethernet2",
    "lab-ios1": "GigabitEthernet1/0/5",
}
IOS = "lab-ios1"
VID = 777
RUN = secrets.token_hex(3)
nb, jobs = netbox(), Jobs()


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def one(path):
    return nb.call("GET", path)["results"][0]


def merge(branch):
    nb.call("POST", f"plugins/branching/branches/{branch['id']}/merge/", {"commit": True})
    for _ in range(60):
        if nb.call("GET", f"plugins/branching/branches/{branch['id']}/")["status"]["value"] == "merged":
            return
        time.sleep(2)
    raise SystemExit(f"FAIL branch {branch['name']} did not merge")


def change(name, edit):
    """Do `edit(api)` in a new branch and merge it."""
    branch = nb.call("POST", "plugins/branching/branches/", {"name": f"{name}-{RUN}"})
    while branch["status"]["value"] != "ready":
        time.sleep(2)
        branch = nb.call("GET", f"plugins/branching/branches/{branch['id']}/")
    inside = netbox()
    inside.session.headers["X-NetBox-Branch"] = branch["schema_id"]
    edit(inside)
    merge(branch)


def port(switch, name):
    return one(f"dcim/interfaces/?device={switch}&name={name}")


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


def parts_of_the_standard():
    """An NTP server more and the TACACS+ server with its key go to one switch of each kind; the NTP server away again. The key
    stays: from then on the lab switches meet the standard."""
    store, key = Vault(), "Lab-" + secrets.token_hex(8)
    row = {name: one(f"dcim/devices/?name={name}") for name in ("lab-sw1", IOS)}
    both = ",".join(row)
    before = store.get("templates/write")
    store.put("templates/write", other="x")
    try:
        chosen = {"switches": "lab-sw1", "blocks": "aaa", "passwords": "again"}
        digest = plan(**chosen)[0]
        why = "no password stored for tacacs"
        refused("a password nobody stored stops it", "intent", why, approval=digest, **chosen)
    finally:
        store.put("templates/write", **(before | {"tacacs": key}))
    try:
        for device in row.values():
            local = (device["local_context_data"] or {}) | {
                "ntp": {"servers": ["192.0.2.10", "192.0.2.11", "192.0.2.12"]}
            }
            nb.call("PATCH", f"dcim/devices/{device['id']}/", {"local_context_data": local})
        text = push(both, blocks="ntp,aaa")
        expect("the first is watched before the second", "Give trouble a minute" in text)
        expect("the new server is among the lines", "ntp server 192.0.2.12" in text)
    finally:
        for device in row.values():
            local = {"local_context_data": device["local_context_data"]}
            nb.call("PATCH", f"dcim/devices/{device['id']}/", local)
    push(both, blocks="ntp")
    digest, nothing, text = plan(both, blocks="aaa", passwords="again")
    expect("a password can be sent again", (nothing, "<secret tacacs>" in text), (False, True))
    text += "\n".join(
        jobs.run(
            *("NetOps write", "intent"), switches=both, blocks="aaa", passwords="again", approval=digest
        )
    )
    expect("nobody ever sees it", key in text, False)


def cut_off():
    """The steps of the push job close the management port of lab-sw2; the switch opens it again (lab/cutoff.yml)."""
    for path in ("automation/write/_send.yml", "lab/cutoff.yml"):
        write = f"mkdir -p /tmp/cut/{path.rsplit('/', 1)[0]} && cat > /tmp/cut/{path}"
        inside("runner", "sh", "-c", write, data=(ROOT / path).read_text(encoding="utf-8"))
    said = inside(
        *("runner", "sh", "-c"),
        "cd /tmp/cut && ansible-playbook lab/cutoff.yml -i 172.31.0.12, -u netops-rw 2>&1; rm -rf /tmp/cut",
        env={"ANSIBLE_PASSWORD": (STATE / "lab/lab_rw_password").read_text().strip()},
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
    managed = (
        {d["name"] for d in nb.call("GET", "dcim/devices/?tag=netbox-managed")["results"]}
        if nb.call("GET", "extras/tags/?slug=netbox-managed")["count"]
        else set()
    )
    if IOS not in managed:
        refused(
            "a switch without a baseline is refused", "intent plan", "no merged baseline", switches=IOS
        )
    if set(SWITCHES) - managed:
        name = f"baseline-{RUN}"
        subprocess.run(["sh", "automation/intent-baseline.sh", name, *SWITCHES], cwd=ROOT, check=True)
        merge(one(f"plugins/branching/branches/?name={name}"))
    everything = ",".join(SWITCHES)
    expect("the baselines send nothing", plan(everything)[1])

    before = {switch: port(switch, name) for switch, name in SWITCHES.items()}
    sites = {one(f"dcim/devices/?name={switch}")["site"]["id"] for switch in SWITCHES}

    def edit(api):
        vlans = {
            site: api.call("POST", "ipam/vlans/", {"site": site, "vid": VID, "name": "push-test"})["id"]
            for site in sites
        }
        for switch, row in before.items():
            body = {"description": f"push test {RUN}"}
            if switch == IOS:
                body |= {
                    "mode": "access",
                    "untagged_vlan": vlans[one(f"dcim/devices/?name={IOS}")["site"]["id"]],
                }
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
        for site in sites:
            for vlan in api.call("GET", f"ipam/vlans/?vid={VID}&site_id={site}")["results"]:
                api.call("DELETE", f"ipam/vlans/{vlan['id']}/")

    change("push", edit)
    try:
        push(everything)
        for switch, row in before.items():
            now = nb.call("GET", f"dcim/interfaces/{row['id']}/")["description"]
            expect(f"{switch} in NetBox", now, f"push test {RUN}")

        def rename(name):
            def edit(api):
                for vlan in api.call("GET", f"ipam/vlans/?vid={VID}")["results"]:
                    api.call("PATCH", f"ipam/vlans/{vlan['id']}/", {"name": name})

            return edit

        change("rejected", rename("two words"))
        for switch in ("lab-sw1", IOS):
            digest, _, _ = plan(switch)
            why = "Push failed and was rolled back; running equals startup"
            refused(
                f"{switch}: a rejected line is rolled back",
                "intent",
                why,
                switches=switch,
                approval=digest,
            )
        digest, _, _ = plan("lab-sw1,lab-core1")
        refused(
            "the switches after a failed one are left alone",
            "intent",
            "Not touched: lab-core1",
            switches="lab-sw1,lab-core1",
            approval=digest,
        )
        change("accepted", rename("push-test"))
        expect("nothing of it is left", plan(everything)[1])

        uplink = port("lab-sw1", "Ethernet1")
        change(
            "cut", lambda api: api.call("PATCH", f"dcim/interfaces/{uplink['id']}/", {"enabled": False})
        )
        try:
            refused(
                "closing the uplink is refused",
                "intent plan",
                "may be the way to this switch",
                switches="lab-sw1,lab-sw2",
            )
        finally:
            change(
                "uncut",
                lambda api: api.call("PATCH", f"dcim/interfaces/{uplink['id']}/", {"enabled": True}),
            )
    finally:
        change("undo", undo)
    push(everything)
    parts_of_the_standard()
    cut_off()
    print("PUSH PASSED")


if __name__ == "__main__":
    main()
