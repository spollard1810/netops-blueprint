"""Aruba ClearPass: what each endpoint is (camera, phone, printer, ...). Reads only; no policy or endpoint is changed.

How it is asked is in connection.yml, which field means what in mapping.yml.
"""

from pathlib import Path

from netops_inventory import mapping, rest
from netops_inventory.endpoints import IDENTITY, normalize

FOLDER = Path(__file__).parent
FIELDS = IDENTITY


def load_mapping(overrides=None):
    return mapping.read(FOLDER / "mapping.yml", "clearpass", overrides).require("mac")


def read(fields, settings=None):
    """(rows, mapped fields no row has). ClearPass before 6.14 has no `profile`."""
    rows = rest.read(FOLDER, "endpoints", settings)
    known = {name for row in rows for name in row}
    return rows, [path for path in fields.sources() if rows and path.split(".")[0] not in known]


def records(rows, fields):
    """The rows in our terms (netops_inventory.endpoints.IDENTITY); `mac` is None when it is not a MAC address."""
    return [
        {name: fields.get(name, row) for name in FIELDS} | {"mac": normalize(fields.get("mac", row))}
        for row in rows
    ]


def feed(url, secret, ca=None):
    """The list for the appliance's feeds (netops.feeds)."""
    if set(secret) != {"client_id", "client_secret"}:
        raise ValueError("ClearPass requires a client ID and a client secret")
    settings = {"CLEARPASS_URL": url, "CLEARPASS_CA": ca}
    settings |= {f"CLEARPASS_{name.upper()}": value for name, value in secret.items()}
    rows = rest.read(FOLDER, "endpoints", settings)
    return [
        {"id": row["id"], "mac": normalize(row["mac_address"]), "status": row["status"]} for row in rows
    ]
