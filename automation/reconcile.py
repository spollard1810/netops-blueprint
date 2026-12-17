"""AWX job: reconcile explicit SolarWinds and NetBox identities, never infer admission."""

import json
import os
import re
import sys
from ipaddress import ip_interface
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from netops_inventory import intake
from netops_inventory import swis as orion
from netops_inventory.model import identifier, label

POLLERS = ("N.Status.ICMP.Native", "N.ResponseTime.ICMP.Native")


def unique(items, reason):
    if len(items) > 1:
        raise ValueError(reason)
    return items[0] if items else None


def validate(policy):
    if set(policy) != {"source", "mode", "import", "enroll"} or policy["mode"] not in ("plan", "apply"):
        raise ValueError("expected explicit policy and mode")
    identifier(policy["source"])
    for group, key in [("import", "node_id"), ("enroll", "device_id")]:
        rows = policy[group]
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("use a bounded site wave")
        ids = set()
        for row in rows:
            expected = (
                {"node_id", "name", "address", "site", "role", "device_type", "machine_type"}
                if group == "import"
                else {"device_id", "serial", "engine_id", "name", "address"}
            )
            if set(row) != expected or type(row[key]) is not int or row[key] < 1 or row[key] in ids:
                raise ValueError("invalid or duplicate approval")
            ids.add(row[key])
            identifier(row["name"])
            ip = ip_interface(row["address"]).ip
            if (
                str(ip) != row["address"]
                or ip.is_multicast
                or ip.is_unspecified
                or ip.is_loopback
                or ip.is_link_local
            ):
                raise ValueError("invalid address")
            if group == "import":
                for field in ["site", "role", "device_type"]:
                    identifier(row[field])
                label(row["machine_type"], 255)
            elif type(row["engine_id"]) is not int or row["engine_id"] < 1 or not label(row["serial"]):
                raise ValueError("invalid engine or serial")
    for key in ["address", "name"]:
        values = [row[key] for row in policy["import"] + policy["enroll"]]
        if len(values) != len(set(values)):
            raise ValueError("overlapping authority")


class Cycle:
    def __init__(self, nb, swis, policy):
        validate(policy)
        self.nb = nb
        self.swis = swis
        self.policy = policy
        self.apply = policy["mode"] == "apply"
        self.counts = {
            "created_devices": 0,
            "created_nodes": 0,
            "bound_ids": 0,
            "created_pollers": 0,
            "planned": 0,
            "conflicts": [],
        }
        self.refs = {}

    def query(self, sql, **params):
        return self.swis("Query", {"query": sql, "parameters": params})["results"]

    def one(self, path, **params):
        page = self.nb("GET", path, {**params, "limit": 2})
        if page["count"] != len(page["results"]):
            raise ValueError("ambiguous NetBox match")
        return unique(page["results"], "ambiguous NetBox match")

    def ref(self, path, slug):
        if (path, slug) not in self.refs:
            obj = self.one("dcim/" + path, slug=slug)
            if not obj or obj["slug"] != slug:
                raise ValueError("missing NetBox prerequisite")
            self.refs[path, slug] = obj["id"]
        return self.refs[path, slug]

    def binding(self, node_id):
        return self.one("dcim/devices", cf_orion_key=f"{self.policy['source']}:{node_id}")

    def import_one(self, row, observations):
        key = str(row["node_id"])
        seen = observations.get(key)
        if (
            not seen
            or (seen["caption"], seen["reported_ip"], seen["machine_type"])
            != (row["name"], row["address"], row["machine_type"])
            or seen["review"] == "address-conflict"
        ):
            raise ValueError("missing or changed Orion identity")
        ref = f"{self.policy['source']}:{key}"
        fields = {"orion_key": ref, "orion_ip": row["address"], "orion_model": seen["machine_type"]}
        body = {
            "site": self.ref("sites", row["site"]),
            "role": self.ref("device-roles", row["role"]),
            "device_type": self.ref("device-types", row["device_type"]),
        }
        obj = self.binding(key)
        named = self.one("dcim/devices", name=row["name"])
        address = self.one("ipam/ip-addresses", address=row["address"])
        if address and (
            not obj or (address.get("assigned_object") or {}).get("device", {}).get("id") != obj["id"]
        ):
            raise ValueError("IP already assigned elsewhere")
        if not obj:
            if named or self.one("dcim/devices", cf_orion_ip=row["address"]):
                raise ValueError("unowned NetBox match")
            if not self.apply:
                self.counts["planned"] += 1
                return
            self.nb(
                "POST",
                "dcim/devices",
                {**body, "name": row["name"], "custom_fields": fields, "status": "inventory"},
            )
            self.counts["created_devices"] += 1
            obj = self.binding(key)
            named = self.one("dcim/devices", name=row["name"])
        if (
            not obj
            or not named
            or obj["id"] != named["id"]
            or obj.get("tenant")
            or any(obj[k]["id"] != v for k, v in body.items())
            or any(obj["custom_fields"].get(k) != v for k, v in fields.items())
        ):
            raise ValueError("NetBox binding drift")

    def approved(self, row):
        obj = self.nb("GET", f"dcim/devices/{row['device_id']}", {})
        ip = obj.get("primary_ip4") or obj.get("primary_ip6")
        if (
            obj["id"] != row["device_id"]
            or obj.get("tenant")
            or obj["status"]["value"] != "active"
            or "solarwinds-approved" not in {t["slug"] for t in obj["tags"]}
            or obj["serial"] != row["serial"]
            or obj["name"] != row["name"]
            or not ip
            or str(ip_interface(ip["address"]).ip) != row["address"]
        ):
            raise ValueError("NetBox admission changed")
        return obj["custom_fields"].get("orion_key")

    def enroll_one(self, row):
        current = self.approved(row)
        source = self.policy["source"]
        if current and not re.fullmatch(re.escape(source) + r":[1-9][0-9]*", current):
            raise ValueError("other monitor owns binding")
        node = int(current.split(":")[1]) if current else 0
        engine = row["engine_id"]
        if self.query("SELECT EngineID FROM Orion.Engines WHERE EngineID=@engine", engine=engine) != [
            {"EngineID": engine}
        ]:
            raise ValueError("unknown monitoring engine")
        expected = {
            "IPAddress": row["address"],
            "Caption": row["name"],
            "EngineID": engine,
            "ObjectSubType": "ICMP",
        }

        def find(key):
            return unique(
                self.query(
                    "SELECT NodeID, IPAddress, Caption, EngineID, ObjectSubType FROM Orion.Nodes WHERE IPAddress=@ip OR Caption=@caption OR NodeID=@id",
                    ip=row["address"],
                    caption=row["name"],
                    id=key,
                ),
                "ambiguous Orion identity",
            )

        existing = find(node)
        if not existing:
            if node:
                raise ValueError("bound node missing; no automatic recreation")
            if not self.apply:
                self.counts["planned"] += 1
                return
            if self.approved(row) != current:
                raise ValueError("approval changed")
            uri = self.swis("Create/Orion.Nodes", expected)
            match = re.search(r"/Orion\.Nodes/NodeID=([1-9][0-9]*)$", uri, re.I)
            if not match:
                raise ValueError("uncertain node creation")
            node = int(match[1])
            existing = find(node)
            self.counts["created_nodes"] += 1
        if (
            not node
            or not existing
            or existing["NodeID"] != node
            or any(existing.get(k) != v for k, v in expected.items())
        ):
            raise ValueError("unowned or conflicting Orion match")
        owner = self.binding(node)
        if owner and owner["id"] != row["device_id"]:
            raise ValueError("duplicate NodeID")
        key = f"{source}:{node}"
        if not current:
            if self.approved(row) is not None:
                raise ValueError("binding changed")
            self.nb("PATCH", f"dcim/devices/{row['device_id']}", {"custom_fields": {"orion_key": key}})
            self.counts["bound_ids"] += 1
        if self.approved(row) != key:
            raise ValueError("NodeID readback failed")

        def missing():
            present = self.query(
                "SELECT PollerType, Enabled FROM Orion.Pollers WHERE NetObject=@target",
                target=f"N:{node}",
            )
            needed = []
            for name in POLLERS:
                found = unique([p for p in present if p["PollerType"] == name], "duplicate poller")
                if not found:
                    needed.append(name)
                elif found["Enabled"] is not True:
                    raise ValueError("disabled poller")
            return needed

        for poller in missing():
            if not self.apply:
                self.counts["planned"] += 1
                continue
            if self.approved(row) != key or find(node) != existing:
                raise ValueError("monitoring identity changed")
            self.swis(
                "Create/Orion.Pollers",
                {
                    "NetObject": f"N:{node}",
                    "NetObjectID": node,
                    "NetObjectType": "N",
                    "PollerType": poller,
                    "Enabled": True,
                },
            )
            self.counts["created_pollers"] += 1
        if self.apply and missing():
            raise ValueError("poller readback failed")

    def run(self):
        rows = orion.collect_nodes(self.query)
        observations = {r["node_id"]: r for r in intake.assess(rows, [])["candidates"]} if rows else {}
        for group, key in [("import", "node_id"), ("enroll", "device_id")]:
            for row in self.policy[group]:
                try:
                    if group == "import":
                        self.import_one(row, observations)
                    else:
                        self.enroll_one(row)
                except ValueError as exc:
                    self.counts["conflicts"].append(
                        {"scope": group, "id": row[key], "reason": str(exc)}
                    )
        return self.counts


def execute(bundle):
    with TemporaryDirectory() as folder, requests.Session() as client:
        client.trust_env = False

        def pem(name):
            path = Path(folder) / name
            path.write_text(bundle[name])
            return str(path)

        cert = (pem("client.crt"), pem("client.key"))
        ca = pem("ca.crt")
        origin = "https://netops-machine.awx.svc.cluster.local:18448"

        def request(method, url, **kw):
            r = client.request(method, url, allow_redirects=False, timeout=(5, 40), **kw)
            if not 200 <= r.status_code < 300:
                service = (
                    "NetBox"
                    if url.startswith(origin + "/api/")
                    else "Vault"
                    if url.startswith(origin + "/v1/")
                    else "SolarWinds"
                )
                raise RuntimeError(f"{service} HTTP {r.status_code}")
            return r.json()

        def nb(method, path, data):
            return request(
                method,
                origin + "/api/" + path + "/",
                headers={"Authorization": bundle["netbox"]},
                cert=cert,
                verify=ca,
                **({"params": data} if method == "GET" else {"json": data}),
            )

        def vault(method, path, **kw):
            return request(method, origin + "/v1/" + path, cert=cert, verify=ca, **kw)

        token = vault("POST", "auth/approle/login", json=bundle["login"])["auth"]["client_token"]
        source = bundle["policy"]["source"]

        def lookup(path):
            return vault("GET", "netops/data/" + path, headers={"X-Vault-Token": token})["data"]["data"]

        read = lookup("sources/" + source)
        write = (
            lookup("writers/" + source)
            if bundle["policy"]["enroll"] and bundle["policy"]["mode"] == "apply"
            else None
        )
        trust = pem("source.crt") if bundle.get("source.crt") else True

        def swis(action, data):
            auth = read if action == "Query" else write
            if not auth:
                raise ValueError("no monitoring writer")
            args = orion.authentication(auth)
            return request(
                "POST",
                bundle["url"].rstrip("/") + orion.ROOT + action,
                json=data,
                verify=trust,
                **args,
            )

        return Cycle(nb, swis, bundle["policy"]).run()


if __name__ == "__main__":
    try:
        report = execute(json.loads(Path(os.environ["NETOPS_JOB_FILE"]).read_text()))
    except Exception as exc:
        print(json.dumps({"failed": str(exc) if type(exc) is RuntimeError else type(exc).__name__}))
        sys.exit(1)
    print(json.dumps(report))
    sys.exit(2 if report["conflicts"] else 0)
