"""Lab only, in a disposable guest: python -m lab.controller_off, after lab.push_live (lab-sw1 needs its baseline)

Semaphore and its runners are stopped, as when somebody switches the controller off or replaces it (docs/platform.md):
  * the health page says so, and the form Plan push in NetBox says that Semaphore does not answer
  * what somebody types on a switch is backed up and listed in NetBox all the same, and Netdisco reads the switches on
  * once they run again a push can be planned, and a job starts by its schedule
About 20 minutes, most of it waiting for the normal schedules.
"""

import json
import time

import requests

from lab.base_live import SWITCH, follows
from lab.push_live import device, expect, form, jobs, plan, until
from tools.setup.services import compose, sql


def controller():
    """The services of the profile `jobs`: Semaphore and its runners."""
    services = json.loads(compose("config", "--format", "json"))["services"]
    return sorted(name for name, service in services.items() if "jobs" in service.get("profiles", ()))


def answers():
    """Whether Semaphore answered the health page, which asks once a minute."""
    page = "http://127.0.0.1:8083/api/v1/endpoints/_semaphore/statuses"
    reply = requests.get(page, timeout=20)
    reply.raise_for_status()
    return reply.json()["results"][-1]["success"]


def tasks():
    """The newest jobs of all projects."""
    projects = [project["id"] for project in jobs.http.call("GET", "/projects")]
    return [
        task
        for number in projects
        for task in jobs.http.call("GET", f"/project/{number}/tasks/last?limit=50") or []
    ]


def without(names):
    until("the health page says that Semaphore is down", lambda: not answers())
    status, log, _ = form("PlanPush", device=[device(SWITCH)["id"]])
    expect(
        "Plan push says why it cannot work",
        (status == "completed", "Semaphore does not answer" in log),
        (False, True),
    )
    since = time.time()
    follows()

    def read():
        newest = sql("netdisco", "SELECT extract(epoch FROM max(last_macsuck)) FROM device")
        return float(newest[0][0]) > since

    until("Netdisco has read the switches by its schedule", read, 1200)
    running = compose("ps", "--services", "--status", "running").split()
    expect("no part of the controller ran meanwhile", sorted(set(names) & set(running)), [])


def main():
    names, before = controller(), max(task["id"] for task in tasks())
    until(
        "no job is at work",
        lambda: all(task["status"] in ("success", "error", "stopped") for task in tasks()),
    )
    try:
        compose("stop", *names)
        without(names)
    finally:
        compose("start", *names)
    until("the health page says that Semaphore answers", answers)
    expect("a push can be planned", plan(SWITCH)[1])
    before = max(before, *(task["id"] for task in tasks()))
    until(
        "a job starts by its schedule and succeeds",
        lambda: any(
            task["id"] > before and task.get("schedule_id") and task["status"] == "success"
            for task in tasks()
        ),
        1500,
    )
    print("CONTROLLER OFF PASSED")


if __name__ == "__main__":
    main()
