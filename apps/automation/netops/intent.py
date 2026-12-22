"""Policy data is independent of observed state. No default admission or write capability."""

import re
from copy import deepcopy
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from jinja2 import StrictUndefined
from jinja2.sandbox import ImmutableSandboxedEnvironment
from jsonschema import Draft202012Validator, FormatChecker

from netops_inventory.model import identifier, label, load

from . import change

STAGES = (
    "discovered",
    "inventory_approved",
    "read_only",
    "baselined",
    "audit_only",
    "change_eligible",
    "managed",
    "suspended",
)
MODES = {"authoritative", "required", "audit_only", "approval_required", "unmanaged", "protected"}
PORT_ROLES = {"camera", "wireless-ap", "workstation"}
LOCKED = {
    "routing",
    "authentication",
    "spanning_tree",
    "uplinks",
    "mesh_transit",
    "port_channels",
    "management",
}
DOMAINS = {"hostname", "dns", "logging", "ntp", "vlans", "description", "access_vlan", "lldp"}
# Endpoint interface names per switch platform: the only ports intent (and the observed state) covers.
ENDPOINT_PORTS = {
    "ios": r"(?:FastEthernet|GigabitEthernet|TenGigabitEthernet)\d+(?:/\d+){1,2}",
    "nxos": r"Ethernet\d+/\d+",
    "eos": r"Ethernet\d+(?:/\d+)?",
    "aos": r"\d+(?:/\d+)?",
    "aoscx": r"\d+/\d+/\d+",
}


def merge(base, overlay):
    for key, value in overlay.items():
        if isinstance(value, dict) and value and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = deepcopy(value)
    return base


@lru_cache(maxsize=8)
def validator(root):
    schema = load(root / "schema.yml")
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


@lru_cache(maxsize=16)
def template(source):
    return ImmutableSandboxedEnvironment(undefined=StrictUndefined).from_string(source)


def ticket(value):
    if not re.fullmatch("CHG-[0-9]+", value):
        raise ValueError("expected a reviewed ticket")
    return value


def revision(value):
    if not re.fullmatch("[a-f0-9]{40}", value):
        raise ValueError("full archive revision required")
    return value


def _policy(policy, device):
    if set(policy) != {"max_age_minutes", "profiles", "resources", "contexts", "devices"}:
        raise ValueError("unexpected policy fields")
    age = policy["max_age_minutes"]
    if type(age) is not int or not 1 <= age <= 10080:
        raise ValueError("invalid observation age")
    for name, rule in policy["resources"].items():
        if (
            name not in DOMAINS | LOCKED
            or set(rule) != {"owner", "mode", "severity"}
            or rule["mode"] not in MODES
            or rule["severity"] not in {"critical", "high", "medium", "low"}
        ):
            raise ValueError("invalid ownership")
        identifier(rule["owner"])
        if name in LOCKED and rule["mode"] not in {"protected", "unmanaged"}:
            raise ValueError("protected domain")
    for name, values in policy["profiles"].items():
        if name not in PORT_ROLES or not values or values.keys() - {"description", "access_vlan"}:
            raise ValueError("invalid port profile")
    pin = policy["devices"][device.name]
    if (
        pin.keys()
        - {
            "serial",
            "firmware",
            "region",
            "stage",
            "protected_ports",
            "baseline",
            "exceptions",
            "decisions",
        }
        or pin["stage"] not in STAGES
    ):
        raise ValueError("invalid scope or lifecycle")
    for key in ("serial", "firmware"):
        label(pin[key])
    if any(not isinstance(pin.get(key, []), list) for key in ("decisions", "exceptions")):
        raise ValueError("list review decisions explicitly")
    if pin.get("region"):
        identifier(pin["region"])
    if not isinstance(pin.get("protected_ports", []), list):
        raise ValueError("expected protected port list")
    for name in pin.get("protected_ports", []):
        label(name)
    if "baseline" in pin:
        base = pin["baseline"]
        if set(base) != {"ticket", "revision", "reviewer"}:
            raise ValueError("explicit approval required")
        ticket(base["ticket"])
        revision(base["revision"])
        label(base["reviewer"])
    if (
        pin["stage"] in ("baselined", "audit_only", "change_eligible", "managed")
        and "baseline" not in pin
    ):
        raise ValueError("stage requires a reviewed baseline")
    return pin


def resolve(device, file, root=Path("intent"), *, read=load):
    policy = read(file)
    pin = _policy(policy, device)
    values = {"hostname": device.name}
    selectors = {
        "region": pin.get("region"),
        "site": device.site,
        "role": device.role,
        "platform": device.platform,
        "model": device.model,
        "device": device.name,
    }
    for layer in policy["contexts"]:
        if layer.keys() - {"file", *selectors} or not re.fullmatch(r"[a-z0-9_-]+\.yml", layer["file"]):
            raise ValueError("invalid layer")
        if all(label(layer[k]) == selectors[k] for k in layer.keys() - {"file"}):
            partial = read(file.parent / layer["file"])
            validator(root).validate(partial)
            merge(values, partial)
    protected = set(device.transit_ports).union(pin.get("protected_ports", []))
    for port, cfg in list(values.get("interfaces", {}).items()):
        profile = cfg["profile"]
        if profile in {"mesh-transit", "protected", "uplink"}:
            if cfg.keys() != {"profile"}:
                raise ValueError("commands cannot target protected interfaces")
            protected.add(port)
            del values["interfaces"][port]
            continue
        if port in protected:
            raise ValueError("transit port cannot be an endpoint")
        values["interfaces"][port] = policy["profiles"].get(profile, {}) | cfg
    if not values.get("interfaces"):
        values.pop("interfaces", None)
    validator(root).validate(values)
    if any(
        not s.isprintable() or s.strip() != s
        for s in [
            values["hostname"],
            *values.get("interfaces", {}),
            *(v["description"] for v in values.get("interfaces", {}).values() if "description" in v),
        ]
    ):
        raise ValueError("invalid line break or whitespace")
    rules = policy["resources"]
    for key in list(values.keys() - {"interfaces"}):
        if rules[key]["mode"] in {"unmanaged", "protected"}:
            del values[key]
    ports = values.get("interfaces", {})
    for port, cfg in list(ports.items()):
        for key in list(cfg.keys() - {"profile"}):
            if rules[key]["mode"] in {"unmanaged", "protected"}:
                del cfg[key]
        if cfg.keys() == {"profile"}:
            del ports[port]
    if not ports:
        values.pop("interfaces", None)
    if pin["stage"] in STAGES[:2]:
        raise ValueError("not admitted for audit")
    kind = device.platform if device.platform in {"panos", "ion"} else "switch"
    if device.platform in {"aruba-wlc", "aruba-ap"}:
        raise ValueError("controller owner required")
    if any(not re.fullmatch(ENDPOINT_PORTS.get(device.platform, "(?!)"), p) for p in ports):
        raise ValueError("unsupported platform interface name")
    ignored = []
    if kind != "switch":
        ignored = sorted(values.keys() - {"hostname"})
        values = {k: v for k, v in values.items() if k == "hostname"}
    if not values:
        raise ValueError("no managed resources")
    # NetBox's text serializer trims outer whitespace. Hash the same representation.
    source = (root / "templates" / f"{kind}.j2").read_text(encoding="utf-8").strip()
    obj = SimpleNamespace(name=device.name, platform=SimpleNamespace(slug=device.platform))
    rendered = template(source).render(device=obj, netops_intent=values).strip()
    if not rendered:
        raise ValueError("empty preview")
    return {
        "pin": pin,
        "target": asdict(device),
        "values": values,
        "rules": rules,
        "protected": sorted(protected),
        "unsupported": ignored,
        "max_age_minutes": policy["max_age_minutes"],
        "template": source,
        "kind": kind,
        "rendered": rendered,
        "revision": change.digest(
            [
                asdict(device),
                pin,
                rules,
                values,
                source,
                sorted(protected),
                ignored,
                policy["max_age_minutes"],
            ]
        ),
    }
