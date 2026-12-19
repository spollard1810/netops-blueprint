"""Orion Information Service transport shared by the intake, jobs and reconciliation."""

import json
import os

from .model import Device
from .source import endpoint, request

ROOT = "/SolarWinds/InformationService/v3/Json/"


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


def collect_nodes(query):
    total = query("SELECT COUNT(NodeID) AS Total FROM Orion.Nodes")[0]["Total"]
    if type(total) is not int or not 0 <= total <= 100_000:
        raise ValueError("SolarWinds count out of bounds")
    result = []
    cursor = 0
    while len(result) < total:
        batch = query(
            "SELECT TOP 500 NodeID, IPAddress, Caption, MachineType FROM Orion.Nodes WHERE NodeID > @cursor ORDER BY NodeID",
            cursor=cursor,
        )
        if not batch or len(batch) > min(500, total - len(result)):
            raise ValueError("incomplete SolarWinds result")
        for row in batch:
            node = row["NodeID"]
            if type(node) is not int or node <= cursor:
                raise ValueError("unordered or duplicate SolarWinds NodeID")
            cursor = node
        result.extend(batch)
    if (
        len(result) != total
        or query("SELECT COUNT(NodeID) AS Total FROM Orion.Nodes")[0]["Total"] != total
    ):
        raise ValueError("inventory changed; rerun the review")
    return result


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
