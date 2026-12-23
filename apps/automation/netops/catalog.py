from functools import lru_cache
from pathlib import Path

import yaml

from netops_inventory.model import PLATFORMS, Device, Facts

COMPONENTS = {
    "interfaces": ("interface-templates", ("type", "mgmt_only", "enabled", "poe_mode", "poe_type")),
    "console-ports": ("console-port-templates", ("type",)),
    "console-server-ports": ("console-server-port-templates", ("type",)),
    "power-ports": ("power-port-templates", ("type", "maximum_draw", "allocated_draw")),
    "module-bays": ("module-bay-templates", ("position",)),
    "device-bays": ("device-bay-templates", ()),
}


@lru_cache(maxsize=8)
def models(root):
    index = {}
    for path in sorted(root.glob("*.yaml")):
        row = yaml.safe_load(path.read_text(encoding="utf-8"))
        index.setdefault((row["manufacturer"], row["model"]), []).append(row)
    return index


def known(library: Path, device: Device) -> bool:
    """Whether the catalog has this device's model, so that its hardware can be compared with it."""
    return bool(_rows(library, device))


def _rows(library, device):
    manufacturer = PLATFORMS[device.platform].vendor
    if manufacturer == "Aruba":
        manufacturer = "HPE"
    return models(library / "device-types" / manufacturer).get((manufacturer, device.model), [])


def definition(library: Path, device: Device, facts: Facts) -> dict:
    matches = _rows(library, device)
    if len(matches) != 1:
        raise ValueError(f"{device.name}: expected one approved community model")
    row = matches[0]
    accepted = {row["model"], row.get("part_number")}
    if device.platform == "ion":
        accepted.add(row["model"].replace(" ", "-"))
    if facts.model not in accepted:
        raise ValueError(f"{device.name}: hardware does not match inventory")
    return row


def components(row):
    for section, (path, fields) in COMPONENTS.items():
        for item in row.get(section, []):
            yield (
                "dcim/" + path,
                {k: item[k] for k in ("name", "label", "description", *fields) if k in item},
            )
