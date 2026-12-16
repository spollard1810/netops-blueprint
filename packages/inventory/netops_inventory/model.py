import re
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

import yaml

PLATFORMS = {
    "ios": "Cisco",
    "nxos": "Cisco",
    "aoscx": "Aruba",
    "aos": "Aruba",
    "aruba-wlc": "Aruba",
    "aruba-ap": "Aruba",
    "eos": "Arista",
    "panos": "Palo Alto Networks",
    "ion": "Palo Alto Networks",
}


class UniqueLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ValueError("duplicate YAML key or unsupported merge")
        return result


def load(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)


def identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", value):
        raise ValueError("expected a lowercase identifier")
    return value


def label(value: str, limit: int = 100) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > limit:
        raise ValueError("expected a non-empty printable label")
    return value.strip()


@dataclass(frozen=True)
class Device:
    name: str
    address: str
    platform: str
    site: str
    role: str
    model: str
    source_id: str | None  # Only a staged provisioning request may lack a NodeID.
    element_id: str = ""
    transit_ports: tuple[str, ...] = ()

    def __post_init__(self):
        for value in (self.name, self.site, self.role):
            identifier(value)
        if self.platform not in PLATFORMS:
            raise ValueError(f"{self.name}: unknown platform")
        if (
            not isinstance(self.address, str)
            or "%" in self.address
            or str(ip_address(self.address)) != self.address
        ):
            raise ValueError(f"{self.name}: expected canonical IP address")
        label(self.model)
        if self.platform in {"aruba-wlc", "aruba-ap"} and self.role not in (
            {"wlc"} if self.platform == "aruba-wlc" else {"ap", "mesh-portal", "mesh-point"}
        ):
            raise ValueError("wireless platform and role mismatch")
        if not isinstance(self.transit_ports, (list, tuple)):
            raise ValueError("transit_ports must be a list")
        object.__setattr__(self, "transit_ports", tuple(label(p, 64) for p in self.transit_ports))
        if self.source_id is not None and not re.fullmatch(r"[1-9][0-9]{0,9}", self.source_id):
            raise ValueError("expected quoted SolarWinds NodeID")
        if self.platform == "ion":
            if not re.fullmatch(r"[0-9]{1,40}", self.element_id):
                raise ValueError("expected quoted ION element ID")
        elif self.element_id:
            raise ValueError("element ID only supported on ION")


@dataclass(frozen=True)
class Facts:
    model: str
    serial: str
    version: str
    interfaces: tuple[str, ...] = ()

    def __post_init__(self):
        for value in (self.model, self.serial, self.version):
            label(value)
        if not isinstance(self.interfaces, (list, tuple)):
            raise ValueError("expected interface list")
        object.__setattr__(self, "interfaces", tuple(label(i, 64) for i in self.interfaces))
        if len(set(self.interfaces)) != len(self.interfaces):
            raise ValueError("duplicate interface name")


def inventory(path: Path) -> list[Device]:
    devices = [Device(**record) for record in load(path)]
    if not devices:
        raise ValueError("empty inventory")
    if any(d.source_id is None for d in devices):
        raise ValueError("pending SolarWinds registration cannot enter operational inventory")
    for field in ("name", "address", "source_id", "element_id"):
        values = [getattr(d, field) for d in devices if getattr(d, field)]
        if len(set(values)) != len(values):
            raise ValueError(f"duplicate {field}")
    return devices
