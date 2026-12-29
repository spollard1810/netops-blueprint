"""Reviewed camera inventory policy. No API access, DNS or secret lookups."""

from ipaddress import ip_address

from .model import identifier, label, load
from .netdisco import mac


def prefix(name):
    return "AXIS_" + identifier(name).upper().replace("-", "_")


def _ip(value):
    if not isinstance(value, str) or "%" in value:
        raise ValueError("expected a literal IP address")
    try:
        address = ip_address(value)
    except ValueError:
        raise ValueError("expected a literal IP address") from None
    if (
        str(address) != value
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
        or getattr(address, "ipv4_mapped", None)
    ):
        raise ValueError("expected a canonical unicast IP address")
    return address


def bindings(entries):
    """Optional network annotations keyed by recorder and immutable API ID."""
    result = {}
    for key, c in entries.get("cameras", {}).items():
        if (
            not isinstance(c, dict)
            or "recorder" not in c
            or c.keys()
            - {"recorder", "external_id", "serial", "mac", "expected", "http_check_ip", "site"}
        ):
            raise ValueError("invalid camera annotation fields")
        identity = (identifier(c["recorder"]), label(c.get("external_id", key)))
        if identity[0] not in entries["recorders"] or identity in result:
            raise ValueError("unknown or duplicate recorder binding")
        if "site" in c and identifier(c["site"]) not in entries["recorders"][identity[0]].get(
            "camera_sites", []
        ):
            raise ValueError("camera site outside reviewed recorder scope")
        if "mac" in c:
            mac(label(c["mac"]))
        if "serial" in c:
            label(c["serial"])
        if "expected" in c:
            pair = c["expected"]
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("expected requires [switch, port]")
            identifier(pair[0])
            label(pair[1])
        result[identity] = c
    return result


def approved_checks(annotations, excluded):
    checks = {}
    for key, binding in annotations.items():
        if "http_check_ip" not in binding:
            continue
        address = _ip(binding["http_check_ip"])
        if not address.is_private or str(address) in excluded:
            raise ValueError("HTTP diagnostics require a reviewed internal camera IP")
        checks[key] = (str(address), binding.get("serial"))
    return checks


def validate(entries, devices=()):
    if (
        not isinstance(entries, dict)
        or entries.keys() - {"recorders", "cameras"}
        or not isinstance(entries.get("recorders"), dict)
        or not isinstance(entries.get("cameras", {}), dict)
    ):
        raise ValueError("expected a recorders mapping and optional cameras mapping")
    addresses = {d.address for d in devices}
    names = set()
    serials = set()
    ids = set()
    for name, entry in entries["recorders"].items():
        key = prefix(name)
        if key in names:
            raise ValueError(f"{name}: recorder names collide after environment normalization")
        names.add(key)
        if (
            not isinstance(entry, dict)
            or "address" not in entry
            or entry.keys()
            - {
                "address",
                "netbox_id",
                "serial",
                "camera_type_id",
                "camera_role_id",
                "camera_sites",
                "camera_max_additions",
            }
        ):
            raise ValueError(f"{name}: unknown recorder fields; keep logins out of this file")
        if "camera_sites" in entry:
            sites = entry["camera_sites"]
            if (
                not isinstance(sites, list)
                or not sites
                or len({identifier(s) for s in sites}) != len(sites)
            ):
                raise ValueError(f"{name}: expected distinct approved camera site slugs")
        address = str(_ip(entry["address"]))
        if address in addresses:
            raise ValueError(f"{name}: duplicate recorder or managed device address")
        addresses.add(address)
        if "serial" in entry:
            serial = label(entry["serial"])
            if serial != entry["serial"] or serial in serials:
                raise ValueError(f"{name}: invalid or duplicate recorder serial")
            serials.add(serial)
        for field in ("camera_type_id", "camera_role_id"):
            if field in entry and (type(entry[field]) is not int or entry[field] <= 0):
                raise ValueError(f"{name}: expected positive {field}")
        limit = entry.get("camera_max_additions", 0)
        if type(limit) is not int or limit < 0:
            raise ValueError(f"{name}: expected camera_max_additions of zero or more")
        if "netbox_id" in entry:
            pk = entry["netbox_id"]
            if type(pk) is not int or pk <= 0 or pk in ids:
                raise ValueError(f"{name}: expected a unique positive integer netbox_id")
            ids.add(pk)
    return approved_checks(bindings(entries), addresses)


def read(path, devices=()):
    entries = load(path)
    validate(entries, devices)
    return entries
