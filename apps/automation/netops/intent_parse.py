"""Offline partial configuration projections. Never feed an entire archive into remediation."""

import json
import re
from ipaddress import IPv4Address

from defusedxml import ElementTree
from hier_config import Platform, get_hconfig

DRIVERS = {
    "ios": Platform.CISCO_IOS,
    "eos": Platform.ARISTA_EOS,
    "nxos": Platform.CISCO_NXOS,
    "aos": Platform.HP_PROCURVE,
    "aoscx": Platform.ARUBA_AOSCX,
}


def resources(values):
    result = {k: v for k, v in values.items() if k != "interfaces"}
    for port, spec in values.get("interfaces", {}).items():
        for key, value in spec.items():
            if key != "profile":
                result[f"{key}:{port}"] = value
    return result


def _single(rows):
    if len(rows) > 1:
        raise ValueError("ambiguous singleton")
    return rows[0] if rows else None


def _servers(rows, pattern):
    servers = []
    for line in rows:
        match = re.fullmatch(pattern, line)
        if match:
            servers.extend(str(IPv4Address(ip)) for ip in match[1].split())
    return list(dict.fromkeys(servers))


def _vlans(rows):
    vids = set()
    for row in rows:
        if not re.match(r"vlan \d", row):
            continue
        for part in row[5:].split(","):
            bounds = part.split("-")
            start, end = int(bounds[0]), int(bounds[-1])
            if len(bounds) > 2 or not 1 <= start <= end <= 4094:
                raise ValueError("invalid range")
            vids.update(range(start, end + 1))
    return sorted(vids)


def project(spec, raw):
    platform = spec["target"]["platform"]
    if platform == "panos":
        root = ElementTree.fromstring(raw)
        name = _single(
            [node.text for node in root.findall("./devices/entry/deviceconfig/system/hostname")]
        )
        if root.tag != "config" or not name:
            raise ValueError("unavailable firewall identity")
        return {"hostname": name}
    if platform == "ion":
        element = json.loads(raw)["element"]
        if str(element["id"]) != spec["target"]["element_id"] or not element["name"]:
            raise ValueError("unexpected ION identity")
        return {"hostname": element["name"]}
    text = raw.decode("utf-8")
    if re.search(r"(?im)^[ \t]*(?:%|invalid input|access denied)|--more--", text):
        raise ValueError("partial configuration")
    tree = get_hconfig(DRIVERS[platform], text)
    rows = [line.text for line in tree]
    host = _single([r[9:].strip('"') for r in rows if r.startswith("hostname ")])
    if not host:
        raise ValueError("unrecognized configuration")
    ports = {obj.text[10:]: [c.text for c in obj] for obj in tree if obj.text.startswith("interface ")}
    state = {"hostname": host}
    values = spec["values"]
    if "ntp" in values:
        # Address membership only. Never collapse VRF, key or source selectors into global NTP.
        if any(
            r.startswith("ntp server ") and not re.fullmatch(r"ntp server [0-9.]+(?: prefer)?", r)
            for r in rows
        ):
            raise ValueError("unsupported NTP server attributes")
        state["ntp"] = _servers(rows, r"ntp server ([0-9.]+)(?: prefer)?")
    if "dns" in values:
        state["dns"] = _servers(rows, r"ip (?:name-server|dns server-address(?: priority \d+)?) (.+)")
    if "logging" in values:
        if any(re.match(r"logging (?:server|host) (?![0-9])", r) for r in rows):
            raise ValueError("unrecognized logging destination")
        state["logging"] = _servers(rows, r"logging (?:(?:server|host) )?([0-9].*)")
    if "lldp" in values:
        state["lldp"] = _single(
            [
                not r.startswith("no ")
                for r in rows
                if r in ("lldp run", "no lldp run", "feature lldp", "no feature lldp")
            ]
        )
    if "vlans" in values:
        state["vlans"] = _vlans(rows)
    for port, entry in values.get("interfaces", {}).items():
        if port not in ports:
            raise ValueError("managed interface not present in evidence")
        lines = ports[port]
        if any(
            re.match(
                r"(?:switchport (?:mode )?trunk|vlan trunk|channel-group |lag |lacp |port-channel )", r
            )
            for r in lines
        ):
            raise ValueError("unexpected aggregate or transit interface")
        if "description" in entry:
            prefix = "name " if platform == "aos" else "description "
            state["description:" + port] = _single(
                [r[len(prefix) :].strip('"') for r in lines if r.startswith(prefix)]
            )
        if "access_vlan" in entry:
            state["access_vlan:" + port] = _single(
                [
                    int(m[1])
                    for r in lines
                    if (
                        m := re.fullmatch(
                            r"(?:switchport access vlan|vlan access|untagged vlan) (\d+)", r
                        )
                    )
                ]
            )
    return {key: state[key] for key in resources(values)}
