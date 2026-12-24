"""Hardware models and their ports: catalog/library (the NetBox community library, tools/catalog.py) and catalog/own
(yours: the same format, one YAML file per model; it wins over the library)."""

import gzip
import json
from functools import lru_cache
from pathlib import Path

import yaml

from netops_inventory.model import PLATFORMS, Device, Facts

ATTRIBUTES = (
    "manufacturer",
    "model",
    "slug",
    "part_number",
    "u_height",
    "is_full_depth",
    "airflow",
    "subdevice_role",
    "weight",
    "weight_unit",
)
COMPONENTS = {
    "interfaces": ("interface-templates", ("type", "mgmt_only", "enabled", "poe_mode", "poe_type")),
    "console-ports": ("console-port-templates", ("type",)),
    "console-server-ports": ("console-server-port-templates", ("type",)),
    "power-ports": ("power-port-templates", ("type", "maximum_draw", "allocated_draw")),
    "module-bays": ("module-bay-templates", ("position",)),
    "device-bays": ("device-bay-templates", ()),
}


def vendor(platform):
    """The manufacturer a platform's models are filed under."""
    name = PLATFORMS[platform].vendor
    return "HPE" if name == "Aruba" else name


@lru_cache(maxsize=8)
def models(library: Path, maker: str):
    """{name in lower case: [device types]}; a type has two names, its model and its part number."""
    path = library / "library" / f"{maker.lower().replace(' ', '-')}.jsonl.gz"
    types = {}
    if path.is_file():
        for line in gzip.decompress(path.read_bytes()).splitlines():
            row = json.loads(line)
            types[row["slug"]] = row
    for path in sorted((library / "own").glob("*.yaml")):
        row = yaml.safe_load(path.read_text(encoding="utf-8"))
        if row["manufacturer"] == maker:
            types[row["slug"]] = row
    index = {}
    for row in types.values():
        for name in {row["model"].lower(), (row.get("part_number") or row["model"]).lower()}:
            index.setdefault(name, []).append(row)
    return index


def exact(library: Path, platform: str, name: str):
    """The device type with exactly this model or part number, or None. Never a similar one: its ports differ."""
    found = models(library, vendor(platform)).get(name.lower(), [])
    return found[0] if len(found) == 1 else None


def mentioned(library: Path, platform: str, text: str):
    """The device type a text such as "Cisco Catalyst 9300-24T Switch" names, or None when it names none or several."""
    index, words = models(library, vendor(platform)), text.lower().split()
    found = {}
    for start in range(len(words)):
        for end in range(start + 1, len(words) + 1):
            for row in index.get(" ".join(words[start:end]).strip("(),;"), []):
                found[row["slug"]] = row
    return next(iter(found.values())) if len(found) == 1 else None


def definition(library: Path, device: Device, facts: Facts) -> dict:
    row = exact(library, device.platform, device.model)
    if row is None:
        raise ValueError(f"{device.name}: expected one approved community model")
    if not same(row, device.platform, facts.model):
        raise ValueError(f"{device.name}: hardware does not match inventory")
    return row


def same(row, platform, reported):
    """Whether what a device calls itself is this device type."""
    accepted = {row["model"], row.get("part_number")}
    if platform == "ion":
        accepted.add(row["model"].replace(" ", "-"))
    return reported in accepted


def components(row):
    for section, (path, fields) in COMPONENTS.items():
        for item in row.get(section, []):
            yield (
                "dcim/" + path,
                {k: item[k] for k in ("name", "label", "description", *fields) if k in item},
            )
