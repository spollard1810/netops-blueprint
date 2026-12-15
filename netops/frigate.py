"""Generate a reviewable Frigate 0.18 config. Never resolve or return stream credentials."""

import re

from .cameras import registered


def config(registry):
    cameras = {}
    groups = {}
    streams = set()
    for display, mac, entry in registered(registry):
        if "frigate_stream_env" not in entry:
            continue
        stream = entry["frigate_stream_env"]
        if (
            not isinstance(stream, str)
            or not re.fullmatch("FRIGATE_[A-Z0-9_]+", stream)
            or stream in streams
        ):
            raise ValueError("expected a unique FRIGATE_ environment variable name")
        streams.add(stream)
        key = "cam_" + mac.replace(":", "")
        cameras[key] = {
            "friendly_name": display,
            "ffmpeg": {"inputs": [{"path": "{" + stream + "}", "roles": ["detect"]}]},
            "detect": {"enabled": False},
            "record": {"enabled": False},
            "snapshots": {"enabled": False},
        }
        group = groups.setdefault(
            entry["recorder"], {"cameras": [], "icon": "LuCamera", "order": len(groups)}
        )
        group["cameras"].append(key)
    if not cameras:
        raise ValueError("no cameras approved for Frigate export")
    return {
        "version": "0.18-0",
        "mqtt": {"enabled": False},
        "auth": {"enabled": True},
        "cameras": cameras,
        "camera_groups": groups,
    }
