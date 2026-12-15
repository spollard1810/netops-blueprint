import os
from ipaddress import ip_address

from defusedxml import ElementTree
from requests import RequestException
from requests.auth import HTTPDigestAuth

from .model import identifier, load
from .netdisco import history, mac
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


def read_nvr(name, recorder):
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
    status = request(
        "GET", origin + "nvr/poe/getportstatuses.cgi", params={"schemaversion": 1}, auth=auth
    )
    return {"model": props["ProdNbr"], "version": props["Version"], "ports": ports(status.content)}


def report(devices, registry, sample=None):
    entries = load(registry)
    nvrs = {}
    for name, recorder in entries["recorders"].items():
        try:
            nvrs[name] = load(sample)["recorders"][name] if sample else read_nvr(name, recorder)
        except (
            RequestException,
            RuntimeError,
            KeyError,
            ValueError,
            TypeError,
            ElementTree.ParseError,
        ):
            nvrs[name] = None
    rows = []
    used = set()
    for name, c in entries["cameras"].items():
        key = mac(c["mac"])
        location = (c["recorder"], c["port"])
        if key in used or location in used:
            raise ValueError("duplicate camera or PoE port assignment")
        used.update([key, location])
        nvr = nvrs[c["recorder"]]
        port = nvr["ports"].get(c["port"]) if nvr else None
        issues = []
        if not nvr:
            issues.append("recorder unavailable or identity mismatch")
        elif not port or port["code"] != 1:
            issues.append("check PoE")
        sightings = history(key, devices, sample)
        active = [r for r in sightings if r["active"] and not r["stale"]]
        if not active:
            issues.append("no recent MAC observation")
        elif len(active) > 1:
            issues.append("multiple active locations")
        elif c.get("expected") and [active[0]["device"], active[0]["port"]] != c["expected"]:
            issues.append("unexpected switch port")
        rows.append(
            {
                "name": identifier(name),
                "mac": key,
                "recorder": c["recorder"],
                "port": c["port"],
                "model": nvr["model"] if nvr else None,
                "firmware": nvr["version"] if nvr else None,
                "poe": port,
                "last": sightings[0] if sightings else None,
                "issues": issues,
            }
        )
    return rows
