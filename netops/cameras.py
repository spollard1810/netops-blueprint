import os
from ipaddress import ip_address

from defusedxml import ElementTree
from requests import RequestException
from requests.auth import HTTPDigestAuth

from .model import identifier, label, load
from .netdisco import mac, sightings
from .source import request


def ports(xml):
    root = ElementTree.fromstring(xml)
    result = {}
    for port in root.findall("./GetPortStatusesSuccess/PortStatus"):
        result[int(port.findtext("Port"))] = {
            "code": int(port.findtext("StatusCode")),
            "watts": port.findtext("PowerConsumption"),
            "description": port.findtext("Description"),
        }
    if not result:
        raise ValueError("AXIS did not return PoE port statuses")
    return result


def _verified_nvr(name, recorder):
    address = ip_address(recorder["address"])
    origin = "https://" + (str(address) if address.version == 4 else f"[{address}]") + "/axis-cgi/"
    prefix = "AXIS_" + identifier(name).upper().replace("-", "_")
    auth = HTTPDigestAuth(os.environ[prefix + "_USER"], os.environ[prefix + "_PASSWORD"])
    props = request(
        "POST",
        origin + "basicdeviceinfo.cgi",
        auth=auth,
        json={
            "apiVersion": "1.0",
            "method": "getProperties",
            "params": {"propertyList": ["ProdNbr", "SerialNumber", "Version"]},
        },
    ).json()["data"]["propertyList"]
    if props["SerialNumber"] != recorder["serial"]:
        raise ValueError("recorder identity mismatch")
    return origin, auth, props


def pull(registry, name):
    recorder = load(registry)["recorders"][identifier(name)]
    origin, auth, _ = _verified_nvr(name, recorder)
    response = request(
        "GET", origin + "externalipdeviceinfo/list.cgi", params={"schemaversion": 2}, auth=auth
    )
    listed = ElementTree.fromstring(response.content).find("./ListDevicesSuccess")
    if listed is None:
        raise ValueError("AXIS external device listing not available")
    candidates = []
    for device in listed.findall("Device"):
        external_id = label(device.findtext("Id"))
        camera_name = label(device.findtext("Description") or external_id)
        candidates.append(
            {
                "name": name + "." + camera_name,
                "external_id": external_id,
                "serial": device.findtext("Serialnumber"),
                "address": device.findtext("Address"),
            }
        )
    return candidates


def read_nvr(name, recorder):
    origin, auth, props = _verified_nvr(name, recorder)
    status = request(
        "GET", origin + "nvr/poe/getportstatuses.cgi", params={"schemaversion": 1}, auth=auth
    )
    return {"model": props["ProdNbr"], "version": props["Version"], "ports": ports(status.content)}


def registered(entries):
    registry_rows = []
    used = set()
    for name, camera in entries["cameras"].items():
        key = mac(camera["mac"])
        location = (camera["recorder"], camera["port"])
        if key in used or location in used:
            raise ValueError("duplicate camera or PoE port assignment")
        if location[0] not in entries["recorders"]:
            raise ValueError("unknown camera recorder")
        used.update([key, location])
        recorder = identifier(camera["recorder"])
        display = label(camera.get("camera_name", name))
        qualified = f"{recorder}.{display}"
        if qualified.casefold() in used:
            raise ValueError("duplicate qualified camera name")
        used.add(qualified.casefold())
        registry_rows.append((qualified, key, camera))
    return registry_rows


def read_recorders(entries, snapshot=None):
    nvrs = {}
    for name, recorder in entries["recorders"].items():
        try:
            nvrs[name] = (
                snapshot["recorders"][name] if snapshot is not None else read_nvr(name, recorder)
            )
        except (
            RequestException,
            RuntimeError,
            KeyError,
            ValueError,
            TypeError,
            ElementTree.ParseError,
        ):
            nvrs[name] = None
    return nvrs


def report(devices, registry, sample=None, *, nvrs=None):
    entries = load(registry) if not isinstance(registry, dict) else registry
    registry_rows = registered(entries)
    snapshot = load(sample) if sample else None
    observed = sightings((key for _, key, _ in registry_rows), devices, snapshot, fleet=True)
    if nvrs is None:
        nvrs = read_recorders(entries, snapshot)
    rows = []
    for name, key, c in registry_rows:
        nvr = nvrs.get(c["recorder"])
        port = nvr["ports"].get(c["port"]) if nvr else None
        issues = []
        if not nvr:
            issues.append("recorder unavailable or identity mismatch")
        elif not port or port["code"] != 1:
            issues.append("check PoE")
        recent = observed[key]
        active = [r for r in recent if r["active"] and not r["stale"]]
        if not active:
            issues.append("no recent MAC observation")
        elif len(active) > 1:
            issues.append("multiple active locations")
        elif c.get("expected") and [active[0]["device"], active[0]["port"]] != c["expected"]:
            issues.append("unexpected switch port")
        rows.append(
            {
                "name": name,
                "mac": key,
                "recorder": c["recorder"],
                "port": c["port"],
                "model": nvr["model"] if nvr else None,
                "firmware": nvr["version"] if nvr else None,
                "poe": port,
                "last": recent[0] if recent else None,
                "issues": issues,
            }
        )
    return rows
