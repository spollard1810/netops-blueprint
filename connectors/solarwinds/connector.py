"""Orion Information Service transport shared by the intake, jobs and reconciliation (docs/solarwinds.md)."""

import json
import os
import re
from pathlib import Path

from netops_inventory import mapping
from netops_inventory.model import Device
from netops_inventory.onboard import FIELDS
from netops_inventory.source import Refusal, endpoint, request

ROOT = "/SolarWinds/InformationService/v3/Json/"
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
SECRET = re.compile("community|credential|password|secret|snmpv3", re.I)


def authentication(secret):
    """How a request signs in: {"key"} (an API key, platform 2026.4.1 or later) or {"username", "password"}."""
    if set(secret) == {"key"}:
        return {"headers": {"Authorization": "Bearer " + secret["key"]}}
    if set(secret) == {"username", "password"}:
        return {"auth": (secret["username"], secret["password"])}
    raise ValueError("SolarWinds needs an API key, or a username and a password")


def login(env=os.environ):
    """The stored login: SWIS_KEY, else SWIS_USER and SWIS_PASSWORD."""
    if env.get("SWIS_KEY"):
        return {"key": env["SWIS_KEY"]}
    names = {"username": "SWIS_USER", "password": "SWIS_PASSWORD"}
    return {name: env[variable] for name, variable in names.items() if env.get(variable)}


def refusal(status, secret):
    """What a person can do about an answer other than data, or None."""
    if status == 401 and "key" in secret:
        return (
            "SolarWinds refused the API key. Keys need SolarWinds Platform 2026.4.1 or later; it may also be expired or "
            "need exchanging for a short-lived token first. A username and password works on every version."
        )
    if status == 401:
        return "SolarWinds refused the username or password. For a domain account write DOMAIN\\user."
    if status == 403:
        return "SolarWinds accepted the login but the account may not use the API"
    if status == 404:
        return "No SolarWinds API at this address. The port is 17774 (17778 before 2023.1)."
    return None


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
    """The one SWIS JSON client: SWIS_URL and a login over the shared HTTPS rules (source.request)."""

    def __init__(self, secret=None):
        self.url = endpoint("SWIS_URL") + ROOT
        self.secret = secret or login()
        self.sign_in = authentication(self.secret)
        self.fingerprint = os.getenv("SWIS_FINGERPRINT") or None

    def post(self, method, body):
        try:
            return request(
                "POST", self.url + method, fingerprint=self.fingerprint, **self.sign_in, json=body
            ).json()
        except Refusal as answer:
            if advice := refusal(answer.status, self.secret):
                raise ValueError(advice) from None
            raise

    def query(self, sql, **params):
        return self.post("Query", {"query": sql, "parameters": params})["results"]


def snapshot():
    """One bounded SWIS snapshot with a matching independent count; never contact a node."""
    return collect_nodes(Client().query)


def custom_properties(query):
    """Names of the node custom properties this SolarWinds server defines."""
    rows = query("SELECT Field FROM Orion.CustomProperty WHERE Table='NodesCustomProperties'")
    return sorted(row["Field"] for row in rows)


# Fields of every node that can say what or where it is, offered next to the custom properties when mapping.
COLUMNS = ("Caption", "SysName", "DNS", "IPAddress", "MachineType", "Vendor", "Location", "group")
# `group` is ours: the names of the SolarWinds groups a node is in, in one text. A mapping picks one with a pattern.
GROUPS = (
    "SELECT M.MemberPrimaryID AS NodeID, M.Container.Name AS GroupName FROM Orion.ContainerMembers M "
    "WHERE M.MemberEntityType = 'Orion.Nodes'"
)


def everything(query):
    """(rows, field names) with every field a mapping may use, to choose from and to preview without asking again."""
    custom = [f"custom.{name}" for name in custom_properties(query)]
    paths = [*COLUMNS, *(p for p in custom if NAME.fullmatch(p[7:]) and not SECRET.search(p))]
    return collect_nodes(query, paths), paths


def column(path):
    """SWQL for one mapped field of a node; `custom.X` is the custom property X."""
    parts = path.split(".")
    # Names go into the query text; only values can be bound as parameters.
    if not all(NAME.fullmatch(part) for part in parts):
        raise ValueError(f"invalid SolarWinds field name {path!r}")
    if SECRET.search(path):
        raise ValueError(f"SolarWinds field {path} can hold a secret and is never read")
    return ".".join(["N", *(["CustomProperties", *parts[1:]] if parts[0] == "custom" else parts)])


def collect_nodes(query, paths=("IPAddress", "Caption", "MachineType")):
    """Every visible node as {"NodeID": ..., <path>: value}. Refuses a list that changed while it was read."""
    grouped, paths = "group" in paths, [path for path in paths if path != "group"]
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
    if grouped:
        groups = {}
        for row in query(GROUPS):
            groups.setdefault(row["NodeID"], set()).add(str(row["GroupName"]))
        for node in result:
            node["group"] = "; ".join(sorted(groups.get(node["NodeID"], ())))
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
    """`collect` against the server in SWIS_URL with the stored login."""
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
