"""Project one approved recorder into native NetBox devices; no plugin or database writes."""

import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from itertools import batched, chain

from netops_inventory import cameras
from netops_inventory.model import label
from netops_inventory.placement import Hold, resolve_site, state

from . import change, recorders

# Published at reconciliation, never inferred from the throttled NetBox timestamp.
# The cam_* custom fields and the choice set are data in gitops/netbox/custom-fields.yml.
STATES = {
    "seen": "Seen",
    "stale": "Stale",
    "unmapped": "Unmapped",
    "review": "Review",
}
FIELDS = (
    "cam_recorder",
    "cam_external_id",
    "cam_display",
    "cam_serial",
    "cam_ip",
    "cam_mac",
    "cam_match",
    "cam_switch",
    "cam_port",
    "cam_vlan",
    "cam_seen",
    "cam_power",
    "cam_discovery",
    "cam_wireless",
    "cam_issues",
    "cam_state",
)


def missing_fields(api):
    """Names of the camera custom fields not yet applied from gitops/netbox."""
    page = api.api("GET", "extras/custom-fields", params={"name": list(FIELDS), "limit": len(FIELDS)})
    if page["next"]:
        raise ValueError("incomplete NetBox custom field lookup")
    return sorted(set(FIELDS) - {row["name"] for row in page["results"]})


def _existing(api, recorder_id):
    found = {}
    count = None
    while True:
        page = api.api(
            "GET",
            "dcim/devices",
            params={
                "cf_cam_recorder": recorder_id,
                "ordering": "id",
                "limit": 100,
                "offset": len(found),
                "fields": "id,name,custom_fields,role,device_type,site",
            },
        )
        if count is None:
            count = page["count"]
        if page["count"] != count or (page["next"] and not page["results"]):
            raise ValueError("camera inventory changed while paging")
        for device in page["results"]:
            fields = device["custom_fields"]
            # NetBox returns select values as {value, label} but accepts only the key on write.
            if isinstance(fields.get("cam_state"), dict):
                fields["cam_state"] = fields["cam_state"]["value"]
            key = fields.get("cam_external_id")
            ref = fields.get("cam_recorder")
            if isinstance(ref, dict):
                ref = ref.get("id")
            if not key or ref != recorder_id or key in found:
                raise ValueError("ambiguous or unowned camera record")
            found[key] = device
        if not page["next"]:
            if len(found) != count:
                raise ValueError("incomplete NetBox camera inventory")
            return found


def _timestamp(value):
    if not value:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(UTC).isoformat()


def _observed(row, old, recorder_id):
    fields = {
        "cam_recorder": recorder_id,
        "cam_external_id": row["external_id"],
        "cam_display": row["name"],
        "cam_serial": row["serial"],
        "cam_ip": row["address"],
        "cam_mac": row["mac"],
        "cam_match": row["match"],
        "cam_issues": "; ".join(row["issues"]) or "No exceptions",
        "cam_state": state(row),
    }
    if old.get("cam_serial") and old["cam_serial"] != row["serial"]:
        raise Hold("Camera identity changed; review replacement before syncing")
    if old.get("cam_mac") and row["mac"] and row["mac"] != old["cam_mac"]:
        raise Hold("Camera MAC changed; verify replacement or address reassignment")
    if old.get("cam_mac") and not row["mac"]:
        fields.update(cam_mac=old["cam_mac"], cam_match="Historical; mapping not verified")
    last = row["last"]
    if fields["cam_state"] in {"review", "unmapped"}:
        return fields
    seen = _timestamp(last["seen"])
    prior = _timestamp(old.get("cam_seen"))
    if seen > datetime.now(UTC).isoformat():
        fields.update(cam_state="review", cam_issues="Future observation timestamp")
        return fields
    if prior and prior > seen:
        if fields["cam_state"] == "seen":
            fields.update(cam_state="review", cam_issues="Older than published observation")
        return fields
    if prior == seen:
        location = (old.get("cam_switch"), old.get("cam_port"), old.get("cam_wireless"))
        incoming = (
            (None, None, f"{last['device']} / {last['port']}")
            if last.get("attachment") == "wireless"
            else (last["device"], last["port"], None)
        )
        if location != incoming:
            fields.update(cam_state="review", cam_issues="Conflicting attachment at published time")
            return fields
    if prior and fields["cam_state"] == "stale":
        # Loss of collection must not replace the last trusted port with inactive evidence.
        return fields
    if last.get("attachment") == "wireless":
        fields.update(
            cam_wireless=f"{last['device']} / {last['port']}",
            cam_switch=None,
            cam_port=None,
            cam_power=None,
            cam_discovery=None,
            cam_vlan=str(last["vlan"]) if last["vlan"] is not None else None,
        )
        if (
            old.get("cam_wireless") != fields["cam_wireless"]
            or old.get("cam_state") != fields["cam_state"]
            or not prior
            or datetime.fromisoformat(seen) - datetime.fromisoformat(prior) >= timedelta(days=1)
        ):
            fields["cam_seen"] = seen
        return fields
    fields["cam_wireless"] = None
    power = row.get("poe") or {}
    location = {
        "cam_switch": last["device"],
        "cam_port": last["port"],
        "cam_vlan": str(last["vlan"]) if last["vlan"] is not None else None,
        "cam_power": power.get("status"),
    }
    fields.update(location)
    # Do not generate a NetBox change log entry per MAC walk for an unchanged port.
    changed = any(old.get(k) != v for k, v in fields.items() if k != "cam_recorder")
    if (
        changed
        or not prior
        or datetime.fromisoformat(seen) - datetime.fromisoformat(prior) >= timedelta(days=1)
    ):
        fields.update(cam_seen=seen, cam_discovery=_timestamp(power.get("discovery")))
    return fields


def changes(rows, existing, pin, sites):
    creates = []
    updates = []
    seen = set()
    names = set()
    states = Counter()
    by_id = {pk: slug for slug, pk in sites.items()}
    for row in sorted(rows, key=lambda item: item["external_id"]):
        key = row["external_id"]
        name = label(row["name"], 64)
        if key in seen or name.casefold() in names:
            raise Hold("Duplicate camera ID or display name")
        seen.add(key)
        names.add(name.casefold())
        device = existing.get(key)
        current = None
        if device:
            current = by_id.get(device["site"]["id"])
            if not current or device["role"]["id"] != pin["camera_role_id"]:
                raise Hold("Existing camera outside approved site or role scope")
        site = resolve_site(row, sites, current)
        last = row["last"]
        if last and last.get("attachment") != "wireless" and last.get("site", site) != site:
            row = dict(row, issues=[*row["issues"], "switch outside camera site"])
        old = device["custom_fields"] if device else {}
        fields = _observed(row, old, pin["netbox_id"])
        states[fields["cam_state"]] += 1
        if device is None:
            creates.append(
                {
                    "name": name,
                    "site": sites[site],
                    "role": pin["camera_role_id"],
                    "device_type": pin["camera_type_id"],
                    "status": "inventory",
                    "custom_fields": fields,
                }
            )
            continue
        diff = {
            k: v
            for k, v in fields.items()
            if k not in ("cam_recorder", "cam_external_id")
            and (_timestamp(old.get(k)) if k in ("cam_seen", "cam_discovery") else old.get(k)) != v
        }
        body = {"id": device["id"]}
        if diff:
            body["custom_fields"] = diff
        if name != device["name"]:
            body["name"] = name
        if len(body) > 1:
            updates.append(body)
    return {
        "create": creates,
        "update": updates,
        "missing": sorted(existing.keys() - seen),
        "states": dict(states),
    }


def _sites(api, slugs):
    sites = {}
    for batch in batched(slugs, 50):
        page = api.api(
            "GET", "dcim/sites", params={"slug": list(batch), "limit": len(batch), "fields": "id,slug"}
        )
        found = {s["slug"]: s["id"] for s in page["results"]}
        if page["next"] or page["count"] != len(batch) or found.keys() != set(batch):
            raise Hold("Check approved camera site slugs and NetBox reader scope")
        sites.update(found)
    return sites


def _assess(api, devices, entries, name):
    pin = entries["recorders"][name]
    if not {"netbox_id", "camera_role_id", "camera_type_id", "camera_sites"} <= pin.keys():
        raise Hold("Pin the recorder ID, camera role, type and physical site scope")
    if recorders.verify({name: pin})["conflicts"]:
        raise Hold("Recorder identity conflict")
    recorder = api.api("GET", f"dcim/devices/{pin['netbox_id']}")
    if not set(FIELDS) <= recorder["custom_fields"].keys():
        raise Hold("Review missing or inactive NetBox camera fields")
    sites = _sites(api, pin["camera_sites"])
    for endpoint, key in (("device-roles", "camera_role_id"), ("device-types", "camera_type_id")):
        api.api("GET", f"dcim/{endpoint}/{pin[key]}", params={"fields": "id"})
    scope = {
        "recorders": {name: pin},
        "cameras": {k: v for k, v in entries.get("cameras", {}).items() if v["recorder"] == name},
    }
    nvrs = cameras.sources(scope)
    source = nvrs[name]
    if source["status"] != "Available":
        raise Hold("Recorder inventory unavailable, invalid or expired")
    rows = cameras.observations(devices, scope, nvrs)
    current = _existing(api, pin["netbox_id"])
    delta = changes(rows, current, pin, sites)
    # A brownfield site may already have unlinked devices. Do not adopt or duplicate them.
    if not delta["missing"]:
        names = (item["name"] for item in chain(delta["create"], delta["update"]) if "name" in item)
        for batch in batched(names, 25):
            page = api.api(
                "GET", "dcim/devices", params={"name": list(batch), "fields": "id", "limit": 1}
            )
            if page["count"]:
                raise Hold("Proposed camera name already exists; reconcile ownership before import")
    return {"recorder": name, "pin": pin, **delta}, source["checked"]


def plan(api, devices, entries, name):
    # Wall clock / source heartbeat is not part of the approval digest. Actual deltas are.
    document, _ = _assess(api, devices, entries, name)
    return document


def preflight(api, devices, entries, name):
    """Read-only assessment. Never return camera payloads or an approval token."""
    try:
        if not os.environ.get("UPDATER_DSN"):
            raise Hold("Preflight requires the read-only PostgreSQL updater; no direct NVR fallback")
        document, checked = _assess(api, devices, entries, name)
    except Hold as exc:
        return {"recorder": name, "blocked": True, "reason": str(exc)}
    missing = len(document["missing"])
    return {
        "recorder": name,
        "inventory_checked": checked,
        "inventory_count": sum(document["states"].values()),
        "states": document["states"],
        "create": len(document["create"]),
        "update": len(document["update"]),
        "missing": missing,
        "blocked": bool(missing),
    }


def publish(api, document, approval):
    change.authorize(document, approval)
    if document.get("missing"):
        raise Hold("Recorder roster shrank; reconcile missing identities before publishing")
    for action, method in [("create", "POST"), ("update", "PATCH")]:
        for batch in batched(document[action], 50):
            api.api(method, "dcim/devices", json=list(batch))
