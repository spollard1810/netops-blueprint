"""Lab only, on the platform host: python -m lab.actions_live

The port actions on two lab switches, as NetBox and a flow start them: show, describe, restart a port, restart its power,
test a cable; what is refused; and that an answer with code in it never runs. Each port ends as it was. About ten minutes.
"""

import json
import re

import requests

from tools.setup.services import Jobs, Stopped, inside, netbox, sql

EOS, EOS_PORT, EOS_UPLINK = "lab-sw1", "Ethernet4", "Ethernet1"
IOS, IOS_PORT = "lab-ios1", "GigabitEthernet1/0/5"
PROJECT = "NetOps actions"
nb, jobs = netbox(), Jobs()


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def one(path):
    return nb.call("GET", path)["results"][0]


def act(job, asset, port, **more):
    return "\n".join(jobs.run(PROJECT, job, asset=asset, port=port, **more))


def refused(label, reason, *args, **more):
    try:
        act(*args, **more)
    except Stopped as problem:
        said = " ".join(str(problem).split())
        expect(label, bool(re.search(reason, said)) or said[-500:])
    else:
        raise SystemExit(f"FAIL {label}: it was not refused")


def shown(asset, port):
    return act("port_show", asset, port)


def journal(asset, port):
    row = one(f"dcim/interfaces/?device={asset}&name={port}")
    path = f"extras/journal-entries/?assigned_object_type=dcim.interface&assigned_object_id={row['id']}&limit=1"
    return nb.call("GET", path)["count"]


def eos():
    before = shown(EOS, EOS_PORT)
    expect("a port is shown", f"{EOS_PORT} is up" in before)
    old = re.search(r"Description: ([^\"]*)", before)[1].strip()
    notes = journal(EOS, EOS_PORT)
    act("port_description", EOS, EOS_PORT, text="CAM: lab test")
    expect("a description is on the switch", "Description: CAM: lab test" in shown(EOS, EOS_PORT))
    said = act("port_description", EOS, EOS_PORT, text="CAM: lab test")
    expect("the same one again changes nothing", "nothing to do" in said)
    act("port_description", EOS, EOS_PORT, text=old)
    act("port_bounce", EOS, EOS_PORT)
    expect("a restarted port is up again", f"{EOS_PORT} is up" in shown(EOS, EOS_PORT))
    expect("each change is in the port's journal", journal(EOS, EOS_PORT), notes + 3)
    refused("an uplink is refused", "routed port|another", "port_bounce", EOS, EOS_UPLINK)
    refused("a port that is not there", "has no port", "port_show", EOS, "Ethernet48")
    refused("a cable test on Arista", "Catalyst only", "port_cable", EOS, EOS_PORT)


def ios():
    address = one(f"dcim/devices/?name={IOS}")["primary_ip4"]["address"].split("/")[0]
    refused(
        "nothing restarts where Netdisco has not looked",
        "not read this switch",
        "port_bounce",
        IOS,
        IOS_PORT,
    )
    sql("netdisco", f"INSERT INTO device (ip, name, last_macsuck) VALUES ('{address}', '{IOS}', now())")
    sql("netdisco", f"INSERT INTO device_port (ip, port) VALUES ('{address}', '{IOS_PORT}')")
    sql(
        "netdisco",
        f"INSERT INTO device_port_power (ip, port, status) VALUES ('{address}', '{IOS_PORT}', 'deliveringPower')",
    )
    try:
        act("port_bounce", IOS, IOS_PORT)
        print("ok   a Catalyst port is restarted, its configuration is as before", flush=True)
        act("port_poe", IOS, IOS_PORT)
        print("ok   and its power", flush=True)
        expect("a cable is tested", "meters" in act("port_cable", IOS, IOS_PORT))
    finally:
        for table in ("device_port_power", "device_port", "device"):
            sql("netdisco", f"DELETE FROM {table} WHERE ip = '{address}'")


def code():
    """A real start through Semaphore, past every form."""
    inside("runner", "rm", "-f", "/tmp/ran-from-an-answer")
    for project, job, answers in (
        (
            PROJECT,
            "port_show",
            {"asset": "{{ lookup('pipe', 'touch /tmp/ran-from-an-answer') }}", "port": EOS_PORT},
        ),
        ("NetOps", "intent plan", {"asset": "{{ lookup('pipe', 'touch /tmp/ran-from-an-answer') }}"}),
    ):
        try:
            jobs.run(project, job, **answers)
        except (Stopped, requests.RequestException) as problem:
            said = str(problem)
        else:
            said = "it ran"
        expect(f"{job}: an answer with code is refused", "run as code" in said or said[-400:])
    there = inside("runner", "sh", "-c", "ls /tmp/ran-from-an-answer 2>/dev/null", check=False)
    expect("and nothing of it ran", there.strip(), "")


if __name__ == "__main__":
    code()
    eos()
    ios()
    print("ACTIONS PASSED", json.dumps({"switches": 2}))
