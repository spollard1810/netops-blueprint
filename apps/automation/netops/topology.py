import re

from .netbox import NetBox


def checked(devices, links):
    names = {d.name for d in devices}
    transit = {(d.name, p) for d in devices for p in d.transit_ports}
    occupied = set()
    for link in links:
        if set(link) != {"a", "b"} or link["a"][0] == link["b"][0]:
            raise ValueError("invalid link")
        for device, port in (link["a"], link["b"]):
            if device not in names or not re.fullmatch(r"[a-zA-Z0-9_./: -]{1,64}", port):
                raise ValueError("invalid port or unapproved endpoint")
            if (device, port) in transit:
                raise ValueError("protected transit port: document the bridge separately")
            if (device, port) in occupied:
                raise ValueError("multiple links for one port")
            occupied.add((device, port))
    return links


def diagram(devices, links, overrides):
    labels = overrides.get("labels", {})
    direction = overrides.get("direction", "LR")
    if direction not in ("LR", "TB", "BT", "RL") or labels.keys() - {d.name for d in devices}:
        raise ValueError("invalid diagram override")
    output = ["flowchart " + direction]
    for d in sorted(devices, key=lambda d: d.name):
        name = labels.get(d.name, d.name)
        if not re.fullmatch("[A-Za-z0-9 ._-]{1,64}", name):
            raise ValueError("invalid diagram label")
        output.append(f'    n_{d.name}["{name} / {d.platform}"]')
    visible = [link for link in links if link not in overrides.get("hide", [])] + overrides.get(
        "add", []
    )
    for link in checked(devices, visible):
        a, p = link["a"]
        b, q = link["b"]
        output.append(f'    n_{a} ---|"{p} to {q}"| n_{b}')
    return "\n".join(output)


def cables(devices, links, apply=False, *, expected=None):
    api = NetBox(apply)
    pending = []
    resolved = {}
    for link in checked(devices, links):
        ends = []
        for name, port in (link["a"], link["b"]):
            if name not in resolved:
                resolved[name] = api.one("dcim/devices", name=name)
            device = resolved[name]
            obj = device and api.one("dcim/interfaces", device_id=device["id"], name=port)
            if not obj or obj["name"] != port or device["name"] != name:
                raise ValueError("missing NetBox endpoint")
            ends.append(obj)
        a, b = ends
        if a["cable"] or b["cable"]:
            if a["cable"] and b["cable"] and a["cable"]["id"] == b["cable"]["id"]:
                continue
            raise ValueError("existing cable conflict; no changes submitted")
        pending.append(
            {
                f"{side}_terminations": [{"object_type": "dcim.interface", "object_id": end["id"]}]
                for side, end in zip("ab", ends, strict=True)
            }
        )
    actions = [
        {"method": "POST", "path": "dcim/cables", "body": dict(body, status="connected")}
        for body in pending
    ]
    if expected is not None and actions != expected:
        raise ValueError("cable endpoints changed after approval; replan")
    for action in actions:
        api.write(**action)
    return api.actions
