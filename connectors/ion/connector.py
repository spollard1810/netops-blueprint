"""Prisma SD-WAN: ION routers through Palo Alto's cloud API. Reads only; never contacts a router itself.

Login: a service account (ION_CLIENT_ID, ION_CLIENT_SECRET) of one tenant service group (ION_TSG_ID).
"""

import json
import os
from pathlib import Path

from requests import RequestException

from netops_inventory import mapping
from netops_inventory.model import Facts
from netops_inventory.onboard import FIELDS
from netops_inventory.source import Refusal, https_origin, request

API = "https://api.sase.paloaltonetworks.com"
AUTH = "https://auth.apps.paloaltonetworks.com"
UNASSIGNED = "1"  # the site a claimed router belongs to until it gets a real one
SILENT = 3  # so many routers in a row without any answer: the others are not asked, or a run could last hours
# Change all the time without anybody changing the configuration.
VOLATILE = {
    "connected",
    "state",
    "admin_suspend_state",
    "admin_renew_state",
    "device_change_mode_state",
}


class Client:
    def __init__(self):
        self.url = https_origin("ION_URL", os.getenv("ION_URL") or API)
        self.auth = https_origin("ION_AUTH_URL", os.getenv("ION_AUTH_URL") or AUTH)
        self.headers = None

    def sign_in(self):
        """A token lasts 15 minutes. The API answers 403 to everything until `profile` was read with it once."""
        tenant = os.environ["ION_TSG_ID"]
        try:
            token = request(
                "POST",
                self.auth + "/auth/v1/oauth2/access_token",
                auth=(os.environ["ION_CLIENT_ID"], os.environ["ION_CLIENT_SECRET"]),
                data={"grant_type": "client_credentials", "scope": f"tsg_id:{tenant}"},
            ).json()["access_token"]
        except Refusal as answer:
            if answer.status in (400, 401, 403):
                raise ValueError(
                    "Palo Alto refused the service account. Check client ID, client secret and TSG ID; "
                    "all three belong together."
                ) from None
            raise
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        try:
            request("GET", self.url + "/sdwan/v2.1/api/profile", headers=self.headers)
        except Refusal as answer:
            if answer.status == 403:
                raise ValueError(
                    "The service account has no access to Prisma SD-WAN. Give it a read-only SD-WAN role "
                    "(Identity & Access) in this tenant."
                ) from None
            raise

    def call(self, method, path, **body):
        if self.headers is None:
            self.sign_in()
        try:
            return request(method, f"{self.url}/sdwan/{path}", headers=self.headers, **body).json()
        except Refusal as answer:
            if answer.status != 401:
                raise
            self.sign_in()
            return request(method, f"{self.url}/sdwan/{path}", headers=self.headers, **body).json()

    def items(self, path):
        """A complete list, or an error: a partial one would look like removed routers."""
        answer = self.call("GET", path)
        rows = answer["items"]
        total = max(answer.get("count") or 0, answer.get("total_count") or 0)
        if answer.get("next_query") or total > len(rows):
            raise ValueError(f"Palo Alto returned only part of {path}")
        return rows


def load_mapping(overrides=None):
    return mapping.read(Path(__file__).with_name("mapping.yml"), "ion", overrides).require(
        "name", "model", "platform", "role"
    )


def read(fields):
    """([{"element": ..., "site": ...}], []): every claimed router with its site."""
    client = Client()
    sites = {site["id"]: site for site in client.items("v4.13/api/sites")}
    return [
        {"element": element, "site": sites.get(element["site_id"], {})}
        for element in client.items("v3.2/api/elements")
    ], []


def records(rows, fields):
    """The rows in our terms (netops_inventory.onboard.FIELDS)."""
    return [
        {"id": str(row["element"]["id"]), **{name: fields.get(name, row) for name in FIELDS}}
        for row in rows
    ]


def _element(client, device):
    element = client.call("GET", f"v3.2/api/elements/{device.element_id}")
    if str(element["id"]) != device.element_id:
        raise ValueError("Palo Alto answered with another router")
    return element


def configuration(client, element):
    """Everything configured on one router and its site. Holds secrets (BGP, cellular): encrypted archive only."""
    router = f"api/sites/{element['site_id']}/elements/{element['id']}"
    if element["site_id"] == UNASSIGNED:
        return {"element": element}
    site = f"api/sites/{element['site_id']}"
    return {
        "element": element,
        "site": client.call("GET", f"v4.13/{site}"),
        "interfaces": client.items(f"v4.21/{router}/interfaces"),
        "wan_links": client.items(f"v2.10/{site}/waninterfaces"),
        "lan_networks": client.items(f"v3.3/{site}/lannetworks"),
        "bgp_peers": client.items(f"v3.0/{router}/bgppeers"),
        "static_routes": client.items(f"v2.3/{router}/staticroutes"),
        "ospf": client.items(f"v2.1/{router}/ospfconfigs"),
        "snmp_agents": client.items(f"v2.1/{router}/snmpagents"),
        "syslog_servers": client.items(f"v2.3/{router}/syslogservers"),
    }


KINDS = {
    "port": "other",
    "bypasspair": "bridge",
    "port_channel": "lag",
    "cellular": "lte",
    "subinterface": "virtual",
    "loopback": "virtual",
    "vlan": "virtual",
    "pppoe": "virtual",
    "virtual_interface": "virtual",
    "service_link": "virtual",
}


def _addresses(client, router, port):
    """Configured addresses; one from DHCP only the router knows."""
    config = port.get("ipv4_config") or {}
    if config.get("type") == "static":
        fixed = (config.get("static_config") or {}).get("address")
        found = [fixed] if fixed else []
        for extra in port.get("secondary_ip_configs") or ():
            if extra.get("ipv4_address"):
                found.append(extra["ipv4_address"])
        return found
    if config.get("type") in ("dhcp", "pppoe"):
        live = client.call("GET", f"v3.9/{router}/interfaces/{port['id']}/status")
        return live.get("ipv4_addresses") or []
    return []


def details(ids):
    """Per router: (id, network in our terms, None) or (id, None, why not). Terms: netops.router_details."""
    client = Client()
    networks, silent = None, 0
    for number in ids:
        if silent == SILENT:
            yield number, None, f"not asked: Palo Alto gave no answer about the {SILENT} before it"
            continue
        try:
            element = client.call("GET", f"v3.2/api/elements/{number}")
            if element["site_id"] == UNASSIGNED:
                silent = 0
                yield number, None, "not assigned to a site in Prisma SD-WAN"
                continue
            networks = networks or {n["id"]: n for n in client.items("v2.1/api/wannetworks")}
            site = f"api/sites/{element['site_id']}"
            router = f"{site}/elements/{number}"
            yield (
                number,
                {
                    "interfaces": [
                        {
                            "name": port["name"],
                            "kind": KINDS.get(port.get("type"), "other"),
                            "enabled": bool(port.get("admin_up")),
                            "description": port.get("description") or "",
                            "mtu": port.get("mtu") or None,
                            "addresses": _addresses(client, router, port),
                        }
                        for port in client.items(f"v4.21/{router}/interfaces")
                        if port.get("name")
                    ],
                    "networks": [
                        {"name": lan.get("name") or "", "prefix": prefix}
                        for lan in client.items(f"v3.3/{site}/lannetworks")
                        for family in ("ipv4_config", "ipv6_config")
                        for prefix in (lan.get(family) or {}).get("prefixes") or ()
                    ],
                    "circuits": [
                        {
                            "name": link.get("name") or link["id"],
                            "provider": (networks.get(link.get("network_id")) or {}).get("name")
                            or "Unknown",
                            "kind": "Private WAN" if link.get("type") == "privatewan" else "Internet",
                            "down_kbps": int((link.get("link_bw_down") or 0) * 1000) or None,
                            "up_kbps": int((link.get("link_bw_up") or 0) * 1000) or None,
                        }
                        for link in client.items(f"v2.10/{site}/waninterfaces")
                    ],
                },
                None,
            )
        except RequestException as error:
            silent += 1
            yield number, None, f"no answer ({type(error).__name__})"
            continue
        except KeyError as error:
            yield number, None, f"answer lacks {error}"
        except (RuntimeError, ValueError) as error:
            yield number, None, str(error)
        silent = 0


def _stable(value):
    """Without what changes by itself, sorted, so that two archives differ only when the configuration did."""
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in value.items() if not k.startswith("_") and k not in VOLATILE}
    if isinstance(value, list):
        return sorted(map(_stable, value), key=lambda item: json.dumps(item, sort_keys=True))
    return value


def collect(device, backup):
    """(facts, configuration as JSON or None) of one router, like the other collectors."""
    client = Client()
    element = _element(client, device)
    config = configuration(client, element)
    ports = tuple(port["name"] for port in config.get("interfaces", ()) if port.get("name"))
    # The API writes "ion 3200"; the datasheet and the catalog "ION 3200".
    model = element["model_name"].replace("ion", "ION", 1)
    facts = Facts(model, element["serial_number"], element["software_version"], ports)
    return facts, json.dumps(_stable(config), sort_keys=True).encode() if backup else None


def status(device):
    """What works right now on one router: connection, BGP sessions and VPN tunnels. Never stored in NetBox."""
    client = Client()
    element = _element(client, device)
    result = {
        "device": device.name,
        "connected": bool(element.get("connected")),
        "software": element.get("software_version"),
        "bgp": [],
        "vpn": [],
    }
    site = element["site_id"]
    if site == UNASSIGNED:
        return result
    router = f"api/sites/{site}/elements/{element['id']}"
    sessions = {row["id"]: row for row in client.items(f"v2.3/{router}/bgppeers/status")}
    for peer in client.items(f"v3.0/{router}/bgppeers"):
        session = sessions.get(peer["id"], {})
        result["bgp"].append(
            {
                "peer": peer.get("name"),
                "address": peer.get("peer_ip"),
                "remote_as": peer.get("remote_as_num"),
                "state": session.get("state", "unknown"),
                "uptime": session.get("uptime"),
            }
        )
    topology = client.call(
        "POST", "v3.6/api/topology", json={"type": "basenet", "nodes": [site], "links_only": False}
    )
    for link in topology.get("links") or ():
        if link.get("type") not in ("vpn", "public-anynet", "private-anynet"):
            continue
        ends = (link.get("source_site_name"), link.get("target_site_name"))
        here = next(
            (n["name"] for n in topology.get("nodes") or () if site in (n.get("site_id"), n.get("id"))),
            None,
        )
        result["vpn"].append(
            {
                "to": ends[0] if ends[1] == here else ends[1],
                "circuit": link.get("source_circuit_name") or link.get("source_wan_network"),
                "status": link.get("status"),
            }
        )
    return result
