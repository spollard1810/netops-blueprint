"""Create one approved Orion node and reconcile missing pollers, never overwrite a node."""

import os
import re
from dataclasses import asdict, replace
from ipaddress import ip_address

from netops_inventory.source import endpoint, request
from netops_inventory.swis import ROOT

from . import change, provision


class Swis:
    def __init__(self):
        self.url = endpoint("SWIS_URL") + ROOT
        self.auth = (os.environ["SWIS_USER"], os.environ["SWIS_PASSWORD"])

    def post(self, method, body):
        return request("POST", self.url + method, auth=self.auth, json=body).json()

    def query(self, sql, **params):
        return self.post("Query", {"query": sql, "parameters": params})["results"]


def _node(order):
    body = {
        "IPAddress": order.device.address,
        "Caption": order.device.name,
        "EngineID": order.engine_id,
        "ObjectSubType": "ICMP",
    }
    if order.credential_id:
        body.update(ObjectSubType="SNMP", SNMPVersion=3)
    return body


def _check(client, order):
    node = _node(order)
    rows = client.query(
        "SELECT NodeID, IPAddress, Caption, EngineID, ObjectSubType, SNMPVersion FROM Orion.Nodes "
        "WHERE IPAddress=@ip OR Caption=@caption OR NodeID=@id",
        ip=order.device.address,
        caption=order.device.name,
        id=order.node_id or 0,
    )
    if not rows and not order.node_id:
        return None
    if len(rows) != 1:
        raise ValueError("missing or ambiguous Orion node")
    row = rows[0]
    if row["NodeID"] != order.node_id:
        raise ValueError("existing node requires independent review and NodeID pin")
    actual = {**row, "IPAddress": str(ip_address(row["IPAddress"]))}
    if any(actual[k] != v for k, v in node.items()):
        raise ValueError("Orion identity, polling engine or profile conflict")
    return order.node_id


def plan(client, order, hardware):
    authority = provision.admission(order, hardware, "solarwinds-approved")
    if client.query(
        "SELECT EngineID FROM Orion.Engines WHERE EngineID=@engine", engine=order.engine_id
    ) != [{"EngineID": order.engine_id}]:
        raise ValueError("unknown polling engine")
    if order.credential_id and client.query(
        "SELECT ID FROM Orion.Credential WHERE ID=@credential", credential=order.credential_id
    ) != [{"ID": order.credential_id}]:
        raise ValueError("missing approved SolarWinds credential reference")
    node_id = _check(client, order)
    pollers = ["N.Status.ICMP.Native", "N.ResponseTime.ICMP.Native"]
    binding = None
    if order.credential_id:
        pollers.extend(["N.Details.SNMP.Generic", "N.Uptime.SNMP.Generic"])
        settings = (
            client.query(
                "SELECT SettingValue FROM Orion.NodeSettings WHERE NodeID=@id AND SettingName=@setting",
                id=node_id,
                setting="ROSNMPCredentialID",
            )
            if node_id
            else []
        )
        if not settings:
            binding = order.credential_id
        elif len(settings) != 1 or str(settings[0]["SettingValue"]) != str(order.credential_id):
            raise ValueError("different SNMPv3 credential binding")
    if node_id:
        seen = set()
        for row in client.query(
            "SELECT PollerType, Enabled FROM Orion.Pollers WHERE NetObject=@target",
            target=f"N:{node_id}",
        ):
            key = row["PollerType"]
            if key in seen:
                raise ValueError("ambiguous poller type")
            seen.add(key)
            if key in pollers:
                if row["Enabled"] is not True:
                    raise ValueError("do not reactivate intentionally disabled pollers")
                pollers.remove(key)
    return {
        "stage": "solarwinds",
        "url": client.url,
        **authority,
        "request": asdict(order),
        "create": _node(order) if not node_id else None,
        "bind": binding,
        "pollers": pollers,
    }


def enroll(order, hardware, devices, approval, *, expected_device_id=None):
    client = Swis()
    document = plan(client, order, hardware)
    if expected_device_id is not None and document["netbox_id"] != expected_device_id:
        raise ValueError("upstream admission ID changed")
    if not approval:
        return {"plan": document, "sha256": change.digest(document)}
    change.authorize(document, approval)
    if document["create"]:
        uri = client.post("Create/Orion.Nodes", document["create"])
        match = re.search(r"/Orion\.Nodes/NodeID=([1-9][0-9]{0,9})$", uri, re.I)
        if not match:
            raise RuntimeError("unknown creation outcome; inspect Orion before replanning")
        order = replace(order, node_id=int(match[1]))
    node_id = _check(client, order)
    if any(d.source_id == str(node_id) and d.name != order.device.name for d in devices):
        raise ValueError("assigned NodeID already belongs to another approved device")
    remaining = plan(client, order, hardware)
    if (
        remaining["netbox_id"] != document["netbox_id"]
        or not set(remaining["pollers"]) <= set(document["pollers"])
        or (remaining["bind"] and not document["bind"])
    ):
        raise ValueError("enrollment scope changed; replan")
    if remaining["bind"]:
        client.post(
            "Create/Orion.NodeSettings",
            {
                "NodeID": node_id,
                "SettingName": "ROSNMPCredentialID",
                "SettingValue": str(remaining["bind"]),
            },
        )
    for poller in remaining["pollers"]:
        client.post(
            "Create/Orion.Pollers",
            {
                "NetObject": f"N:{node_id}",
                "NetObjectID": node_id,
                "NetObjectType": "N",
                "PollerType": poller,
                "Enabled": True,
            },
        )
    final = plan(client, order, hardware)
    if final["pollers"] or final["bind"] or final["netbox_id"] != document["netbox_id"]:
        raise RuntimeError("incomplete monitoring enrollment")
    changed = bool(document["create"] or remaining["bind"] or remaining["pollers"])
    return {
        "status": "verified registration" if changed else "already converged",
        "netbox_id": final["netbox_id"],
        "ticket": order.ticket,
        "inventory_proposal": asdict(replace(order.device, source_id=str(node_id))),
    }
