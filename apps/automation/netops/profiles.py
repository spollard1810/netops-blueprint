"""Render only changes to switch asset location. No arbitrary commands or device session."""

import re

from . import change, collectors


def preview(device, facts, request):
    if device.platform not in collectors.SWITCH_PLATFORMS or device.role not in {
        "core",
        "distribution",
        "leaf",
        "access",
    }:
        raise ValueError("profile is switch-only")
    if set(request) != {"asset", "serial", "version", "location"} or (
        request["asset"],
        request["serial"],
        request["version"],
    ) != (device.name, facts["serial"], facts["version"]):
        raise ValueError("profile identity or firmware mismatch")
    values = request["location"]
    if set(values) != {"before", "after"}:
        raise ValueError("review previous and desired location")
    for value in values.values():
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}", value):
            raise ValueError("use a single site or rack identifier")
    template = 'snmp-server location "{}"' if device.platform == "aos" else "snmp-server location {}"
    changed = values["before"] != values["after"]
    document = {
        "mode": "preview-only",
        "platform": device.platform,
        "request": request,
        "commands": [template.format(values["after"])] if changed else [],
        "inverse": [template.format(values["before"])] if changed else [],
    }
    return {"plan": document, "sha256": change.digest(document)}
