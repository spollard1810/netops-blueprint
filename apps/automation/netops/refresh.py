"""Ask Netdisco to read one switch now. Its own schedule stays the authority; this only shortens the wait.

Works only for a switch Netdisco already polls, so it never opens access to a new device. This is the only user of
Netdisco's web API, with a login that may queue readings; what Netdisco knows is read by connectors/netdisco.
"""

import os
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from connectors.netdisco import connector as netdisco
from netops import Refused
from netops_inventory import source


def observed(device, serial=None):
    """Seconds since Netdisco last read this switch's MAC table."""
    try:
        known, age = netdisco.last_read(device.address)
    except ValueError:
        raise Refused(f"Netdisco does not know {device.name} yet, or knows its address twice") from None
    if serial is not None and known != serial:
        raise Refused(f"Netdisco knows {device.name} with another serial number")
    if age is None or age < 0:
        raise Refused(
            f"Netdisco has not read the MAC table of {device.name} yet; it does so every ten minutes. If it stays like "
            "this, look at its SNMP access (NetOps > Start > Connect a switch)"
        )
    return age


def _login():
    """Request headers with a fresh API key: Netdisco's keys expire after an hour, so none is ever stored."""
    reply = source.request(
        "POST",
        source.endpoint("NETDISCO_URL") + "/login",
        headers={"Accept": "application/json"},
        auth=(os.environ["NETDISCO_USER"], os.environ["NETDISCO_PASSWORD"]),
    ).json()
    return {"Accept": "application/json", "Authorization": reply["api_key"]}


def now(device, timeout=120):
    """Read the switch's MAC table and wait until Netdisco has stored it."""
    outcome = enqueue(device)
    if outcome["status"] == "recent":
        return outcome
    deadline = time.monotonic() + timeout
    # The age only grows until a new read is stored.
    while (age := observed(device)) >= outcome["last_success_age_s"]:
        if time.monotonic() > deadline:
            raise RuntimeError(f"Netdisco did not finish reading {device.name} in {timeout} s")
        time.sleep(3)
    return {**outcome, "status": "done", "last_success_age_s": age}


def discover(devices, limit=50):
    """Have Netdisco read the listed devices it does not know yet; from then on its own schedule polls them."""
    known = netdisco.addresses()
    addresses = set().union(*known.values())
    devices = [device for device in devices if device.address]
    listed = {device.address for device in devices}
    new = [device for device in devices if device.address not in addresses]
    # Rotate sorted batches every 15 minutes so failed targets cannot monopolize discovery.
    if len(new) > limit:
        new.sort(key=lambda device: device.address)
        batches = (len(new) + limit - 1) // limit
        start = (int(time.time()) // 900 % batches) * limit
        batch = new[start : start + limit]
    else:
        batch = new
    if batch:
        jobs = [{"device": device.address, "action": "discover"} for device in batch]
        url = source.endpoint("NETDISCO_URL") + "/api/v1/queue/jobs"
        if not source.request("POST", url, headers=_login(), json=jobs).json().get("success"):
            raise RuntimeError("Netdisco did not accept the request")
    return {
        "listed": len(devices),
        "requested": [device.name for device in batch],
        "next_run": len(new) - len(batch),
        # Still polled, and no address of theirs is listed: remove them in Netdisco, or add them to NetBox.
        "in_netdisco_only": sorted(address for address, every in known.items() if not every & listed),
    }


def _since(stamp):
    """Seconds since a time as Netdisco's API writes it, or None."""
    if not stamp:
        return None
    zone = ZoneInfo(os.getenv("NETDISCO_TIMEZONE", "UTC"))
    return (datetime.now(UTC) - datetime.fromisoformat(stamp).replace(tzinfo=zone)).total_seconds()


def enqueue(device):
    age = observed(device)
    outcome = {"device": device.name, "last_success_age_s": age}
    if age < 60:
        return {**outcome, "status": "recent"}
    base = source.endpoint("NETDISCO_URL") + "/api/v1/queue/"
    headers = _login()
    job = {"device": device.address, "action": "macsuck"}
    recent = source.request("GET", base + "jobs", headers=headers, params={**job, "limit": 1}).json()
    if recent:
        last = recent[0]
        waiting = last["status"] in ("queued", "running")
        # Only one that a worker has will finish: after repeated failures Netdisco leaves a waiting job alone for an hour.
        # It takes a new one from here before all others, however many wait. No worker has one for over ten minutes (its
        # `timeout`): that one belongs to a container that is gone.
        started = _since(last.get("started_stamp"))
        if waiting and last.get("backend") and (started is None or started < 600):
            return {**outcome, "status": "pending"}
        # One that waits and has no user is of the ten-minute round, and may wait long: ask before it.
        of_the_round = waiting and not last.get("username")
        if not of_the_round and _since(last["entered_stamp"]) < 60:
            return {**outcome, "status": "cooldown"}
    result = source.request("POST", base + "jobs", headers=headers, json=[job]).json()
    if not result.get("success"):
        raise RuntimeError("Netdisco did not accept the request")
    return {**outcome, "status": "queued"}
