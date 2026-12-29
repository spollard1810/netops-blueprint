"""Where new devices belong: regions, sites, locations, and why one is held back (docs/connectors.md).

Input is any source's devices in our terms (FIELDS plus "id"); this module knows no vendor, network or NetBox. A
device with a blocking problem is reported and never contacted.
"""

import re
import unicodedata
from collections import Counter, defaultdict
from ipaddress import ip_address, ip_network
from pathlib import Path

from .model import PLATFORMS, identifier, load

LOCATIONS = ("building", "floor", "room")  # outermost first
FIELDS = ("name", "address", "model", "platform", "role", "region", "site", *LOCATIONS)
UNPLACED = "Unplaced"


def slug(value):
    """NetBox slug that is also a valid inventory identifier; "" when nothing usable is left."""
    plain = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:63].rstrip("-")


def _settings(path):
    settings = load(path)
    if not isinstance(settings, dict) or not (
        {"management_networks"}
        <= set(settings)
        <= {
            "management_networks",
            "import_bounds",
            "import_moves",
            "site_owner",
            "new_host_keys",
            "start_with",
            "cloudvision_exceptions",  # does nothing any more; older settings files must still be read
            "read_from_cloudvision",
            "change_approval",
            "placeholder_descriptions",
            "port_actions",
        }
    ):
        raise ValueError(
            f"{path}: expected management_networks, optionally import_bounds, import_moves, site_owner, new_host_keys, "
            "start_with, read_from_cloudvision, change_approval, port_actions and placeholder_descriptions"
        )
    grants = settings.get("port_actions", {})
    if not isinstance(grants, dict):
        raise ValueError(f"{path}: port_actions needs a list of operations per switch")
    for name, actions in grants.items():
        identifier(name)
        # `description` does nothing any more; older settings files must still be read.
        if not isinstance(actions, list) or not all(
            action in ("description", "bounce", "poe", "cable") for action in actions
        ):
            raise ValueError(f"{path}: port_actions for {name} must list only bounce, poe or cable")
    sources = {"solarwinds", "ion", "meraki"}
    bounds = settings.get("import_bounds", {})
    if not isinstance(bounds, dict) or any(
        source not in sources
        or not isinstance(pair, list)
        or len(pair) != 2
        or any(type(n) is not int for n in pair)
        or not 0 < pair[0] <= pair[1]
        for source, pair in bounds.items()
    ):
        raise ValueError(f"{path}: import_bounds needs [minimum, maximum] per source")
    moves = settings.get("import_moves", {})
    if not isinstance(moves, dict) or any(
        source not in sources or type(n) is not int or n < 0 for source, n in moves.items()
    ):
        raise ValueError(f"{path}: import_moves needs the most devices one run may move, per source")
    # Whether backups may record a new switch's SSH key on first contact; deploy/compose/oxidized/targets.sh does it.
    if settings.get("new_host_keys", "record") not in ("record", "refuse"):
        raise ValueError(f"{path}: new_host_keys must be record or refuse")
    return settings


def check_count(path, source, count, *, writing=False):
    """Total visible to the login, before filtering unsupported models or pilot scope. A run that writes needs a
    reviewed range for it (`import_bounds`); a report does not."""
    limits = _settings(path).get("import_bounds", {}).get(source)
    if writing and not limits:
        raise ValueError(
            f"{source} quarantined: read {count}, but {path} has no import_bounds for it; no writes. Add "
            f"import_bounds: {{{source}: [fewest, most]}} with the records you expect this login to see, and have it "
            "reviewed (sh setup.sh onboard, Import and compare). The report without --apply needs none."
        )
    if limits and not limits[0] <= count <= limits[1]:
        raise ValueError(
            f"{source} quarantined: read {count}, expected {limits[0]} to {limits[1]}; no writes"
        )


def reviewed_limits(path, source):
    """(whether the source has import_bounds, the most devices one import may move (`import_moves`) or None)"""
    settings = _settings(path)
    return source in settings.get("import_bounds", {}), settings.get("import_moves", {}).get(source)


def source_owns_site(path):
    """Whether a changed site in the source moves the device in NetBox (`site_owner: source`, the default)."""
    owner = _settings(path).get("site_owner", "source")
    if owner not in ("source", "netbox"):
        raise ValueError(f"{path}: site_owner must be source or netbox")
    return owner == "source"


def read_from_cloudvision(path):
    """A test of (switch name, site): is this Arista switch read through CloudVision (`read_from_cloudvision`: true, or a
    list of sites and switch names) instead of SSH, the default."""
    chosen = _settings(Path(path)).get("read_from_cloudvision") if Path(path).is_file() else None
    if chosen in (None, True, False):
        return lambda name, site: bool(chosen)
    if (
        not chosen
        or not isinstance(chosen, list)
        or not all(isinstance(item, str) and slug(item) for item in chosen)
    ):
        raise ValueError(f"{path}: read_from_cloudvision is true, or a list of sites and switch names")
    wanted = {slug(item) for item in chosen}
    return lambda name, site: bool(wanted & {slug(name), slug(site)})


def start_with(path):
    """Names of the only devices to import for now (`start_with`), or None for all of them."""
    names = _settings(path).get("start_with")
    if names is None:
        return None
    if not isinstance(names, list) or not names:
        raise ValueError(
            f"{path}: start_with is a list of device names; remove the line for all devices"
        )
    return {slug(str(name)) for name in names}


def port_actions(path, name):
    """No grant is implicit in a switch login or membership of an inventory."""
    if not Path(path).is_file():
        return ()
    return _settings(Path(path)).get("port_actions", {}).get(name, ())


def placeholder_descriptions(path):
    """Port descriptions that say nothing, which an automatic one may replace (`placeholder_descriptions`)."""
    words = (
        _settings(Path(path)).get("placeholder_descriptions", ["CAM"]) if Path(path).is_file() else []
    )
    if not isinstance(words, list) or not all(isinstance(word, str) and word for word in words):
        raise ValueError(f"{path}: placeholder_descriptions is a list of descriptions")
    return set(words)


def networks(path):
    """The management networks in inventory/onboarding.yml (examples/onboarding.yml)."""
    settings = _settings(path)
    result = [ip_network(item) for item in settings["management_networks"] or []]
    if not result or any(too_broad(network) for network in result):
        raise ValueError(f"{path}: management_networks must list specific networks, /8 or narrower")
    return result


def too_broad(network):
    """Whether a network is too large to be anybody's management network."""
    return network.prefixlen < 8


def _address(value, allowed):
    try:
        address = ip_address(value or "")
    except ValueError:
        return None, "no usable management address"
    if not any(address in network for network in allowed):
        return str(address), "address outside management_networks"
    return str(address), None


def _device(record, allowed):
    if record["platform"] in PLATFORMS and PLATFORMS[record["platform"]].cloud:
        address, problem = None, None
    else:
        address, problem = _address(record["address"], allowed)
    blocking = [problem] if problem else []
    name = slug(record["name"])
    if not name:
        blocking.append("no usable device name")
    if record["platform"] is None or record["role"] is None:
        blocking.append(f"unsupported model: {record['model'] or 'unknown'}")
    elif record["platform"] not in PLATFORMS:
        raise ValueError(
            f"mapping gives unknown platform {record['platform']}; use: {', '.join(PLATFORMS)}"
        )
    placed = bool(slug(record["site"]))
    return {
        "id": record["id"],
        "name": name or None,
        "address": address,
        "model": record["model"],
        "platform": record["platform"],
        "role": identifier(record["role"]) if record["role"] else None,
        "region": record["region"] if slug(record["region"]) else None,
        "site": record["site"][:100] if placed else UNPLACED,
        # A building only means something inside a known site.
        "location": [record[level][:100] for level in LOCATIONS if slug(record[level])]
        if placed
        else [],
        "blocking": blocking,
        "notes": [] if placed else ["source gives no site"],
    }


def _spelling(devices):
    """One spelling per level and slug: the most common one, so the result does not depend on row order."""
    counts = defaultdict(Counter)
    for device in devices:
        counts["site", slug(device["site"])][device["site"]] += 1
        if device["region"]:
            counts["region", slug(device["region"])][device["region"]] += 1
        for value in device["location"]:
            counts["location", slug(value)][value] += 1
    return {key: min(names, key=lambda name: (-names[name], name)) for key, names in counts.items()}


def place(records, allowed, only=None):
    """{"sites": [...], "devices": [...]}: what NetBox should hold, and why a device is held back."""
    devices = [_device(record, allowed) for record in records]
    if only is not None:
        for device in devices:
            if device["name"] not in only:
                device["blocking"].append("not in start_with")
    # A node that is not imported anyway takes nobody's name.
    wanted = [device for device in devices if not device["blocking"]]
    for field in ("name", "address"):
        count = Counter(device[field] for device in wanted if device[field])
        for device in wanted:
            if count[device[field]] > 1:
                device["blocking"].append(f"{field} used by several devices")
    names = _spelling(devices)
    sites = {}
    for device in devices:
        key, path = slug(device["site"]), [slug(value) for value in device["location"]]
        region = slug(device["region"]) or None
        site = sites.setdefault(key, {"regions": set(), "locations": set()})
        site["regions"].update([region] if region else [])
        site["locations"].update(tuple(path[: depth + 1]) for depth in range(len(path)))
        device.update(site=key, location=path, region=region)
    for device in devices:
        if len(sites[device["site"]]["regions"]) > 1:
            device["notes"].append("site appears in several regions; region left empty")
    result = []
    for key, site in sorted(sites.items()):
        region = next(iter(site["regions"])) if len(site["regions"]) == 1 else None
        result.append(
            {
                "slug": key,
                "name": names["site", key],
                "region": {"slug": region, "name": names["region", region]} if region else None,
                "locations": [
                    {"path": list(path), "name": names["location", path[-1]]}
                    for path in sorted(site["locations"])
                ],
            }
        )
    return {"sites": result, "devices": devices}
