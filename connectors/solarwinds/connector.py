"""Orion Information Service transport shared by the intake, jobs and reconciliation (docs/solarwinds.md)."""

import json
import os
import re
from pathlib import Path

from netops_inventory import mapping
from netops_inventory.model import Device
from netops_inventory.onboard import FIELDS
from netops_inventory.source import endpoint, request

ROOT = "/SolarWinds/InformationService/v3/Json/"
SECRET = re.compile("community|credential|password|secret|snmpv3", re.I)


def authentication(secret):
    if set(secret) == {"key"}:
        return {"headers": {"Authorization": "Bearer " + secret["key"]}}
    if set(secret) == {"username", "password"}:
        return {"auth": (secret["username"], secret["password"])}
    raise ValueError("expected SWIS basic auth or supported bearer key")


def fetch(name, client, send, secret):
    from .intake import assess

    auth = authentication(secret)
    if "auth" in auth:
        client.auth = auth["auth"]
    else:
        client.headers.update(auth["headers"])

    def query(sql, **params):
        return json.loads(send(ROOT + "Query", {"query": sql, "parameters": params}))["results"]

    return assess(collect_nodes(query), [])["candidates"]


class Client:
    """The one SWIS JSON client: SWIS_URL, SWIS_USER, SWIS_PASSWORD over the shared HTTPS rules (source.request)."""

    def __init__(self):
        self.url = endpoint("SWIS_URL") + ROOT
        self.auth = (os.environ["SWIS_USER"], os.environ["SWIS_PASSWORD"])

    def post(self, method, body):
        return request("POST", self.url + method, auth=self.auth, json=body).json()

    def query(self, sql, **params):
        return self.post("Query", {"query": sql, "parameters": params})["results"]


def snapshot():
    """One bounded SWIS snapshot with a matching independent count; never contact a node."""
    return collect_nodes(Client().query)


def custom_properties(query):
    """Names of the node custom properties this SolarWinds server defines."""
    rows = query("SELECT Field FROM Orion.CustomProperty WHERE Table='NodesCustomProperties'")
    return sorted(row["Field"] for row in rows)


def column(path):
    """SWQL for one mapped field of a node; `custom.X` is the custom property X."""
    parts = path.split(".")
    # Names go into the query text; only values can be bound as parameters.
    if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", part) for part in parts):
        raise ValueError(f"invalid SolarWinds field name {path!r}")
    if SECRET.search(path):
        raise ValueError(f"SolarWinds field {path} can hold a secret and is never read")
    return ".".join(["N", *(["CustomProperties", *parts[1:]] if parts[0] == "custom" else parts)])


def collect_nodes(query, paths=("IPAddress", "Caption", "MachineType")):
    """Every visible node as {"NodeID": ..., <path>: value}. Refuses a list that changed while it was read."""
    aliases = {f"p{i}": path for i, path in enumerate(paths) if "." in path}
    select = ", ".join(
        ["N.NodeID"]
        + [column(path) for path in paths if "." not in path]
        + [f"{column(path)} AS {alias}" for alias, path in aliases.items()]
    )
    total = query("SELECT COUNT(NodeID) AS Total FROM Orion.Nodes")[0]["Total"]
    if type(total) is not int or not 0 <= total <= 100_000:
        raise ValueError("SolarWinds count out of bounds")
    result = []
    cursor = 0
    while len(result) < total:
        batch = query(
            f"SELECT TOP 500 {select} FROM Orion.Nodes N WHERE N.NodeID > @cursor ORDER BY N.NodeID",
            cursor=cursor,
        )
        if not batch or len(batch) > min(500, total - len(result)):
            raise ValueError("incomplete SolarWinds result")
        for row in batch:
            node = row["NodeID"]
            if type(node) is not int or node <= cursor:
                raise ValueError("unordered or duplicate SolarWinds NodeID")
            cursor = node
        result.extend({aliases.get(key, key): value for key, value in row.items()} for row in batch)
    if (
        len(result) != total
        or query("SELECT COUNT(NodeID) AS Total FROM Orion.Nodes")[0]["Total"] != total
    ):
        raise ValueError("inventory changed; rerun the review")
    return result


def load_mapping(overrides=None):
    return mapping.read(Path(__file__).with_name("mapping.yml"), "solarwinds", overrides).require(
        "name", "address", "model", "platform", "role"
    )


def collect(query, fields):
    """(rows, custom properties the mapping names but this server does not have). Reads only mapped fields."""
    wanted = {path for path in fields.sources() if path.startswith("custom.")}
    known = {f"custom.{name}" for name in custom_properties(query)} if wanted else set()
    paths = [path for path in fields.sources() if path not in wanted or path in known]
    return collect_nodes(query, paths), sorted(wanted - known)


def read(fields):
    """`collect` against the server in SWIS_URL, SWIS_USER, SWIS_PASSWORD."""
    return collect(Client().query, fields)


def records(rows, fields):
    """The rows in our terms (netops_inventory.onboard.FIELDS)."""
    return [
        {"id": str(row["NodeID"]), **{name: fields.get(name, row) for name in FIELDS}} for row in rows
    ]


def approved_nodes(devices: list[Device]) -> list[dict]:
    client = Client()
    rows = []
    for start in range(0, len(devices), 100):
        params = {f"id{i}": int(d.source_id) for i, d in enumerate(devices[start : start + 100])}
        bind = ",".join("@" + k for k in params)
        rows.extend(
            client.query(
                f"SELECT NodeID, IPAddress, Caption, MachineType FROM Orion.Nodes WHERE NodeID IN ({bind})",
                **params,
            )
        )
    return rows
