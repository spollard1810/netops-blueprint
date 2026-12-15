"""Bounded Netdisco queue adapter. The scheduler remains the reconciliation authority."""

import os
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
    if len(rows) != 1 or rows[0]["serial"] != serial:
        raise ValueError("Netdisco device missing or serial mismatch")
    age = rows[0]["age"]
    if age is None or age < 0:
        raise ValueError("no successful baseline observation")
    return int(age)


def enqueue(device, pin, reason):
    if reason not in {"operator", "event", "gateway"}:
        raise ValueError("unknown refresh reason")
    if reason == "event" and not pin["ports"]:
        raise ValueError("not an event-enabled switch")
    if reason == "gateway" and not pin.get("gateway"):
        raise ValueError("not an approved gateway")
    action = "arpnip" if reason == "gateway" else "macsuck"
    if "REFRESH_INBOX_DSN" in os.environ:
        import psycopg

        dsn = os.environ["REFRESH_INBOX_DSN"]
        if not dsn:
            raise ValueError("missing inbox connection")
        with psycopg.connect(dsn, connect_timeout=4, options="-c statement_timeout=4000") as db:
            if reason == "event":
                accepted = db.execute(
                    "SELECT refresh.events(%s,%s::text[])", (device.site, [device.name])
                ).fetchone()[0]
            else:
                accepted = db.execute(
                    "SELECT refresh.operator(%s,%s,%s)", (device.site, device.name, action)
                ).fetchone()[0]
            if not accepted:
                raise ValueError("target not registered or unavailable")
        return {"device": device.name, "action": action, "status": "requested"}
    age = observed(device, pin["serial"], action)
    outcome = {"device": device.name, "action": action, "last_success_age_s": age}
    if age < 60:
        return {**outcome, "status": "recent"}
    base = source.endpoint("NETDISCO_URL") + "/api/v1/queue/"
    headers = {"Accept": "application/json", "Authorization": os.environ["NETDISCO_API_KEY"]}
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
