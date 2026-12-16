"""Generate site-scoped Mermaid and publish a reviewed PNG as a native NetBox Site attachment."""

import re
from hashlib import sha256

from netops_inventory.model import identifier, load

from . import change, topology

NAME = "Network diagnostics - observed topology"
PATH = "extras/image-attachments"
PREFIX = "NetOps Mermaid / SHA256 "


def render(devices, directory):
    site = identifier(directory.name)
    members = [d for d in devices if d.site == site]
    if not members:
        raise ValueError("empty site")
    return (
        topology.diagram(members, load(directory / "observed.yml"), load(directory / "layout.yml"))
        + "\n"
    )


def publish(api, devices, directory, approval):
    source = render(devices, directory)
    if source != (directory / "observed.mmd").read_text(encoding="utf-8"):
        raise ValueError("stale diagram source; regenerate the proposal")
    image = (directory / "observed.png").read_bytes()
    if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) > 5 * 1024 * 1024:
        raise ValueError("expected a reviewed PNG up to 5 MiB")
    digest = sha256(source.encode() + b"\0" + image).hexdigest()
    if (directory / "observed.sha256").read_text().strip() != digest:
        raise ValueError("stale rendered diagram")
    site = api.one("dcim/sites", slug=directory.name)
    if not site or site["slug"] != directory.name:
        raise ValueError("unrecognized NetBox site")
    target = {"object_type": "dcim.site", "object_id": site["id"], "name": NAME}
    previous = api.one(PATH, **target)
    if previous and (
        any(previous[k] != v for k, v in target.items())
        or not re.fullmatch(PREFIX + "[0-9a-f]{64}", previous["description"])
    ):
        raise ValueError("not a managed site attachment")
    description = PREFIX + digest
    if previous and previous["description"] == description:
        return {"status": "already converged", "attachment": previous["id"]}
    data = {**target, "description": description}
    path = f"{PATH}/{previous['id']}" if previous else PATH
    plan = {
        "url": api.url,
        "path": path,
        "site": directory.name,
        "data": data,
        "previous": previous["description"] if previous else None,
    }
    if not approval:
        return {"plan": plan, "sha256": change.digest(plan)}
    change.authorize(plan, approval)
    created = api.api(
        "PATCH" if previous else "POST",
        path,
        data=data,
        files={"image": ("topology.png", image, "image/png")},
    )
    result = api.one(PATH, **target)
    if (
        not result
        or result["id"] != created["id"]
        or result["description"] != description
        or not result["image"]
    ):
        raise RuntimeError("site image readback mismatch")
    return {"site": directory.name, "attachment": result["id"], "status": "verified site image"}
