"""Lab only, on the platform host: python -m lab.actions_live

The port actions on two lab switches, as NetBox and a flow start them: show, restart a port, restart its power, test a
cable; what is refused; and that an answer with code in it never runs. Each port ends as it was. About ten minutes.

Netdisco never reads the emulated Catalyst, so nothing restarts there; lab/write_check.sh restarts its ports and their power.
"""

import json
import re
import time

from lab import release_review
from tools.setup.services import Jobs, Stopped, compose, netbox

release_review.lab()
EOS, EOS_PORT, EOS_UPLINK = "lab-sw1", "Ethernet4", "Ethernet1"
IOS, IOS_PORT = "lab-ios1", "GigabitEthernet1/0/5"
PROJECT = "NetOps actions"
ENDS = ("success", "error", "stopped")
nb, jobs = netbox(), Jobs()


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def one(path):
    return nb.call("GET", path)["results"][0]


def act(job, asset, port, **more):
    return "\n".join(jobs.run(PROJECT, job, asset=asset, interface=port, **more))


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
    notes = journal(EOS, EOS_PORT)
    act("port_bounce", EOS, EOS_PORT)
    expect("a restarted port is up again", f"{EOS_PORT} is up" in shown(EOS, EOS_PORT))
    expect("each change and how it ended are in the port's journal", journal(EOS, EOS_PORT), notes + 2)
    refused("an uplink is refused", "routed port|another", "port_bounce", EOS, EOS_UPLINK)
    refused("a port that is not there", "has no port", "port_show", EOS, "Ethernet48")
    refused("a cable test on Arista", "Catalyst only", "port_cable", EOS, EOS_PORT)


def ios():
    expect("a Catalyst port is shown", f"{IOS_PORT} is up" in shown(IOS, IOS_PORT))
    refused(
        "nothing restarts where Netdisco has not looked",
        "not read this switch",
        "port_bounce",
        IOS,
        IOS_PORT,
    )


def request():
    """What a launch may carry besides the answers depends on Semaphore's version: another playbook, or a dry run. Whatever it
    does with them, a job that only reads changes nothing."""
    base = f"/project/{jobs.project(PROJECT)}"
    templates = jobs.http.call("GET", base + "/templates")
    template = next(row["id"] for row in templates if row["name"] == "port_show")
    answers = json.dumps({"asset": EOS, "interface": EOS_PORT})
    before, notes = shown(EOS, EOS_PORT), journal(EOS, EOS_PORT)
    for more in ({"playbook": "automation/write/intent.yml"}, {"dry_run": True}):
        body = {"template_id": template, "environment": answers} | more
        task = jobs.http.call("POST", base + "/tasks", body)["id"]
        end = time.monotonic() + 600
        while (now := jobs.http.call("GET", f"{base}/tasks/{task}")["status"]) not in ENDS:
            if time.monotonic() > end:
                raise SystemExit(f"FAIL a launch with {more} does not end")
            time.sleep(2)
        print(f"     a launch with {more} ended with {now}")
    up = f"{EOS_PORT} is up"
    same = (up in before) == (up in shown(EOS, EOS_PORT)) and journal(EOS, EOS_PORT) == notes
    expect("neither of them changed anything", same)


def code():
    """Ansible would run a template in a variable as code. Semaphore passes answers as plain text and takes none that its form
    does not have; this notices when a later version no longer does."""
    # In a runner container of its own: one that waits for jobs ends with the next job.
    look = (
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--user",
        "semaphore",
        "--entrypoint",
        "sh",
        "runner",
        "-c",
    )
    compose(*look, "rm -f /var/lib/semaphore/ran")
    run = "{{ lookup('pipe', 'touch /var/lib/semaphore/ran') }}"
    refused(
        "an answer with code in it is only text",
        "refused: Device: Device name",
        "port_show",
        run,
        EOS_PORT,
    )
    refused(
        "an answer nobody asked for", "not declared", "port_show", EOS, EOS_PORT, automation_dir=run
    )
    expect("and nothing of it ran", "ran" in compose(*look, "ls /var/lib/semaphore").split(), False)


if __name__ == "__main__":
    code()
    request()
    eos()
    ios()
    print("ACTIONS PASSED")
