"""Ask Netdisco to read one switch now. Its own schedule stays the authority; this only shortens the wait.

Works only for a switch Netdisco already polls, so it never opens access to a new device.
"""

import os
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from netops_inventory import netdisco, source


def observed(device, serial, action="macsuck"):
    rows = netdisco.query(
        """SELECT serial, extract(epoch FROM (now() -
            (CASE WHEN %s='macsuck' THEN last_macsuck ELSE last_arpnip END AT TIME ZONE %s))) AS age
            FROM device WHERE ip=%s::inet""",
        (action, os.getenv("NETDISCO_TIMEZONE", "UTC"), device.address),
    )
    if len(rows) != 1 or (serial is not None and rows[0]["serial"] != serial):
        raise ValueError("Netdisco device missing or serial mismatch")
    age = rows[0]["age"]
    if age is None or age < 0:
        raise ValueError("no successful baseline observation")
    return int(age)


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
    outcome = enqueue(device, {"serial": None}, "operator")
    if outcome["status"] in ("recent", "deferred"):
        return outcome
    deadline = time.monotonic() + timeout
    # The age only grows until a new read is stored.
    while (age := observed(device, None)) >= outcome["last_success_age_s"]:
        if time.monotonic() > deadline:
            raise RuntimeError(f"Netdisco did not finish reading {device.name} in {timeout} s")
        time.sleep(3)
    return {**outcome, "status": "done", "last_success_age_s": age}


def discover(devices, limit=50):
    """Have Netdisco read the listed devices it does not know yet; from then on its own schedule polls them."""
    known = {
        row["address"]
        for row in netdisco.query(
            "SELECT host(ip) AS address FROM device UNION SELECT host(alias) FROM device_ip", ()
        )
    }
    devices = [device for device in devices if device.address]
    listed = {device.address for device in devices}
    new = [device for device in devices if device.address not in known]
    if new:
        jobs = [{"device": device.address, "action": "discover"} for device in new[:limit]]
        url = source.endpoint("NETDISCO_URL") + "/api/v1/queue/jobs"
        if not source.request("POST", url, headers=_login(), json=jobs).json().get("success"):
            raise RuntimeError("Netdisco did not accept the request")
    primary = {row["address"] for row in netdisco.query("SELECT host(ip) AS address FROM device", ())}
    return {
        "listed": len(devices),
        "requested": [device.name for device in new[:limit]],
        "next_run": max(0, len(new) - limit),
        # Still polled: remove them in Netdisco, or add them to NetBox.
        "in_netdisco_only": sorted(primary - listed),
    }


def enqueue(device, pin, reason):
    if reason not in {"operator", "event", "gateway"}:
        raise ValueError("unknown refresh reason")
    if reason == "event" and not pin["ports"]:
        raise ValueError("not an event-enabled switch")
    if reason == "gateway" and not pin.get("gateway"):
        raise ValueError("not an approved gateway")
    action = "arpnip" if reason == "gateway" else "macsuck"
    age = observed(device, pin["serial"], action)
    outcome = {"device": device.name, "action": action, "last_success_age_s": age}
    if age < 60:
        return {**outcome, "status": "recent"}
    base = source.endpoint("NETDISCO_URL") + "/api/v1/queue/"
    headers = _login()
    status = source.request("GET", base + "status", headers=headers, params={"since": "5m"}).json()
    if status["queued"] + status["running"] >= 20:
        return {**outcome, "status": "deferred"}
    job = {"device": device.address, "action": action}
    recent = source.request("GET", base + "jobs", headers=headers, params={**job, "limit": 1}).json()
    if recent:
        last = recent[0]
        if last["status"] in ("queued", "running"):
            return {**outcome, "status": "pending"}
        entered = datetime.fromisoformat(last["entered_stamp"]).replace(
            tzinfo=ZoneInfo(os.getenv("NETDISCO_TIMEZONE", "UTC"))
        )
        if (datetime.now(UTC) - entered).total_seconds() < 60:
            return {**outcome, "status": "cooldown"}
    result = source.request("POST", base + "jobs", headers=headers, json=[job]).json()
    if not result.get("success"):
        raise RuntimeError("Netdisco did not accept the request")
    return {**outcome, "status": "queued"}
