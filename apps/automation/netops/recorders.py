"""Verify Git-pinned recorder identities using NetBox's read-only DCIM endpoint."""

from ipaddress import ip_interface
from itertools import batched

from .netbox import NetBox


def verify(recorders):
    if not recorders or any("netbox_id" not in item for item in recorders.values()):
        raise ValueError("NetBox validation requires a nonempty registry and a device ID per recorder")
    approved = {entry["netbox_id"]: (name, entry) for name, entry in recorders.items()}
    if len(approved) != len(recorders):
        raise ValueError("duplicate NetBox device ID")
    api = NetBox()
    problems = []
    for batch in batched(approved, 50):
        page = api.api("GET", "dcim/devices", params={"id": list(batch), "limit": len(batch)})
        found = {row["id"]: row for row in page["results"]}
        if (
            page["next"]
            or page["count"] != len(batch)
            or len(page["results"]) != len(batch)
            or found.keys() != set(batch)
        ):
            raise ValueError("NetBox returned missing, unexpected or duplicate recorder IDs")
        for pk in batch:
            name, pin = approved[pk]
            row = found[pk]
            addresses = {
                str(ip_interface(ip["address"]).ip)
                for field in ("primary_ip4", "primary_ip6")
                if (ip := row.get(field))
            }
            mismatch = []
            if row["name"] != name:
                mismatch.append("name")
            if row["status"]["value"] != "active":
                mismatch.append("status")
            if pin["address"] not in addresses:
                mismatch.append("address")
            if pin.get("serial") and pin["serial"] != row.get("serial"):
                mismatch.append("serial")
            if mismatch:
                problems.append({"recorder": name, "fields": mismatch})
    return {"checked": len(approved), "conflicts": problems}
