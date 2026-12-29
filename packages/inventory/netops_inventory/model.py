import re
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Platform:
    """Everything the code knows about one inventory `platform` value. The only platform table."""

    vendor: str  # NetBox manufacturer of the device type (Aruba types live under HPE in the catalog)
    network_os: str = (
        ""  # ansible_network_os for the writer playbooks (automation/write/); "" = no writes
    )
    oxidized: str = ""  # Oxidized model for configuration archives; "" = no switch archive
    cloud: bool = False  # reached only through the vendor's cloud: needs no management address here

    @property
    def switch(self) -> bool:
        return bool(self.oxidized)


PLATFORMS = {
    "ios": Platform("Cisco", "cisco.ios.ios", "ios"),
    "nxos": Platform("Cisco", "cisco.nxos.nxos", "nxos"),
    "aoscx": Platform("Aruba", "arubanetworks.aoscx.aoscx", "aoscx"),
    "aos": Platform("Aruba", "arubanetworks.aos_switch.arubaoss", "procurve"),
    "aruba-wlc": Platform("Aruba"),
    "aruba-ap": Platform("Aruba"),
    "eos": Platform("Arista", "arista.eos.eos", "eos"),
    "panos": Platform("Palo Alto Networks"),
    "ion": Platform("Palo Alto Networks", cloud=True),
    "meraki": Platform("Cisco", cloud=True),
}
# Device roles that may receive switch archives and writes.
SWITCH_ROLES = frozenset({"access", "core", "distribution", "leaf", "spine", "router"})


class UniqueLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            mark = node.start_mark
            raise ValueError(
                f"{mark.name}, from line {mark.line + 1}: duplicate YAML key or unsupported merge"
            )
        return result


def load(path: Path):
    with path.open(encoding="utf-8") as file:  # a mistake is reported with the name of the file
        return yaml.load(file, Loader=UniqueLoader)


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
    source_id: str | None  # SolarWinds NodeID; None for a device SolarWinds does not know
    element_id: str = ""
    transit_ports: tuple[str, ...] = ()  # to other network devices, as far as the cables are documented
    ap_ports: tuple[str, ...] = ()  # those of them that lead to an access point

    def __post_init__(self):
        for value in (self.name, self.site, self.role):
            identifier(value)
        if self.platform not in PLATFORMS:
            raise ValueError(f"{self.name}: unknown platform")
        if not (self.address == "" and PLATFORMS[self.platform].cloud) and (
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
        for name in ("transit_ports", "ap_ports"):
            ports = getattr(self, name)
            if not isinstance(ports, (list, tuple)):
                raise ValueError(f"{name} must be a list")
            object.__setattr__(self, name, tuple(label(port, 64) for port in ports))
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
    for field in ("name", "address", "source_id", "element_id"):
        values = [getattr(d, field) for d in devices if getattr(d, field)]
        if len(set(values)) != len(values):
            raise ValueError(f"duplicate {field}")
    return devices
