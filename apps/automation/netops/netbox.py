"""Additive NetBox reconciliation. References are negative only in a plan, never on the wire."""

import os
import re

from netops_inventory.source import Refusal, endpoint, request

from .catalog import components


def slug(value):
    return re.sub("[^a-z0-9]+", "-", value.lower()).strip("-")


def every(nb, path, **params):
    rows = []
    while True:
        page = nb.api("GET", path, params={**params, "limit": 500, "offset": len(rows)})
        rows += page["results"]
        if not page["next"]:
            return rows


class NetBox:
    def __init__(self, apply=False):
        self.url = endpoint("NETBOX_URL") + "/api/"
        token = os.environ["NETBOX_TOKEN"]
        self.headers = {"Authorization": ("Bearer " if token.startswith("nbt_") else "Token ") + token}
        self.apply = apply
        self.actions = []
        self.cache = {}
        self.loaded_types = set()

    def api(self, method, path, **kwargs):
        try:
            return request(method, self.url + path + "/", headers=self.headers, **kwargs).json()
        except Refusal as answer:
            # NetBox names the field and the reason; a 401 or 403 has nothing useful in it.
            reason = answer.detail if answer.status == 400 else f"HTTP {answer.status}"
            raise RuntimeError(f"NetBox {method} {path}: {reason}") from None

    def one(self, path, **query):
        if any(isinstance(v, int) and v < 0 for v in query.values()):
            return None
        data = self.api("GET", path, params={**query, "limit": 2})
        if data["count"] > 1:
            raise ValueError(f"ambiguous NetBox {path}")
        return data["results"][0] if data["count"] else None

    def write(self, method, path, body):
        self.actions.append({"method": method, "path": path, "body": body})
        if not self.apply:
            return [] if isinstance(body, list) else {**body, "id": -len(self.actions)}
        return self.api(method, path, json=body)

    def ensure(self, path, body, **query):
        key = (path, tuple(query.items()))
        if key not in self.cache:
            self.cache[key] = self.one(path, **query) or self.write("POST", path, body)
        obj = self.cache[key]
        for k in (
            "name",
            "model",
            "slug",
            "manufacturer",
            "device_type",
            "site",
            "role",
            "platform",
            "type",
            "serial",
        ):
            if k not in body:
                continue
            value = obj.get(k)
            if isinstance(value, dict):
                value = value.get("id", value.get("value"))
            if value != body[k]:
                raise ValueError(f"NetBox {path}: conflicting {k}; review existing object")
        return obj

    def hardware(self, row):
        maker = row["manufacturer"]
        mid = self.ensure("dcim/manufacturers", {"name": maker, "slug": slug(maker)}, slug=slug(maker))[
            "id"
        ]
        attrs = {
            k: row[k]
            for k in (
                "slug",
                "model",
                "part_number",
                "u_height",
                "is_full_depth",
                "airflow",
                "subdevice_role",
                "weight",
                "weight_unit",
            )
            if k in row
        }
        tid = self.ensure("dcim/device-types", dict(attrs, manufacturer=mid), slug=row["slug"])["id"]
        if tid in self.loaded_types:
            return tid
        groups = {}
        for path, fields in components(row):
            groups.setdefault(path, []).append(fields)
        for path, items in groups.items():
            existing = {}
            if tid > 0:
                offset = 0
                while True:
                    page = self.api(
                        "GET", path, params={"device_type_id": tid, "limit": 100, "offset": offset}
                    )
                    for record in page["results"]:
                        existing[record["name"]] = record
                    if not page["next"]:
                        break
                    offset += len(page["results"])
            pending = []
            for item in items:
                previous = existing.get(item["name"])
                if previous is None:
                    pending.append(dict(item, device_type=tid))
                elif "type" in item and previous["type"]["value"] != item["type"]:
                    raise ValueError("existing component type conflict")
            if pending:
                self.write("POST", path, pending)
        self.loaded_types.add(tid)
        return tid

    def reconcile(self, device, facts, row):
        tid = self.hardware(row)
        body = {"name": device.name, "serial": facts.serial, "device_type": tid, "status": "active"}
        for key, path in [("site", "sites"), ("role", "device-roles"), ("platform", "platforms")]:
            name = getattr(device, key)
            body[key] = self.ensure("dcim/" + path, {"name": name, "slug": name}, slug=name)["id"]
        previous = self.one("dcim/devices", serial=facts.serial)
        if previous and previous["name"] != device.name:
            raise ValueError("serial already registered to another name")
        obj = self.ensure("dcim/devices", body, name=device.name)
        did = obj["id"]
        templates = {i["name"].replace("{vc_position:1}", "1"): i for i in row.get("interfaces", [])}
        primary = next((name for name, i in templates.items() if i.get("mgmt_only")), "mgmt-logical")
        for name in sorted(set(facts.interfaces) | {primary}):
            if did < 0 and name in templates:
                # NetBox instantiates device type interfaces during device creation.
                interface = {"id": did}
            else:
                interface = self.one("dcim/interfaces", device_id=did, name=name)
                if interface is None:
                    kind = templates.get(name, {}).get(
                        "type", "virtual" if name == primary else "other"
                    )
                    interface = self.write(
                        "POST",
                        "dcim/interfaces",
                        {"name": name, "device": did, "type": kind, "mgmt_only": name == primary},
                    )
            if name == primary:
                self.management(obj, device.address, interface["id"])

    def management(self, obj, address, iid):
        ipv6 = ":" in address
        key = "primary_ip6" if ipv6 else "primary_ip4"
        old = obj.get(key)
        if old and old["address"].split("/")[0] != address:
            raise ValueError("different primary IP: explicit migration required")
        ip = self.one("ipam/ip-addresses", address=address)
        if ip:
            if (
                ip.get("assigned_object_type") != "dcim.interface"
                or ip.get("assigned_object_id") != iid
            ):
                raise ValueError("management IP ownership conflict")
        else:
            ip = self.write(
                "POST",
                "ipam/ip-addresses",
                {
                    "address": address + ("/128" if ipv6 else "/32"),
                    "assigned_object_type": "dcim.interface",
                    "assigned_object_id": iid,
                    "status": "active",
                },
            )
        if not old:
            self.write("PATCH", f"dcim/devices/{obj['id']}", {key: ip["id"]})


def sync(records, *, apply=False, expected=None):
    def run(write):
        api = NetBox(write)
        for device, facts, row in records:
            api.reconcile(device, facts, row)
        return api.actions

    plan = run(False)
    if expected is not None and plan != expected:
        raise ValueError("NetBox state changed after approval; replan")
    return run(True) if apply and plan else plan
