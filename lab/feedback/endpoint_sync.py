"""One synchronous collection cycle in the isolated guest. No worker or device credentials."""

import json
import os
from datetime import UTC, datetime

import psycopg
from netops_netbox import jobs
from netops_netbox.models import Endpoint

from connectors.netdisco import connector

if os.environ.get("DB_NAME") != "feedback" or os.environ.get("DB_HOST") != "inventory-db":
    raise RuntimeError("Requires the disposable feedback NetBox")

with psycopg.connect(os.environ["NETDISCO_DSN"]) as connection:
    if connection.execute(
        "SELECT current_database(), current_user, has_table_privilege('node', 'INSERT, UPDATE, DELETE')"
    ).fetchone() != ("feedback_nd", "tracker", False):
        raise RuntimeError("Expected the read-only feedback tracker")

# The source is quiescent between simulated polls. Use the normal sync, not a second endpoint writer.
counts = jobs.run()
mac = "02:00:00:00:01:01"
endpoint = Endpoint.objects.get(mac=mac)
# Compare the original source times and ambiguity independently of the NetBox receipt.
fields = connector.load_mapping()
rows = [row for row in connector.records(connector.read(fields)[0], fields) if row["mac"] == mac]
receipt = {
    "collected_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "mac": mac,
    "status": endpoint.status,
    "observed_at": None,
    "port": None,
    "vlan": None,
    "unique": False,
}
if rows:
    if any(row["switch"] != "192.0.2.42" for row in rows):
        raise RuntimeError("Unexpected switch in disposable source")
    selected = next(
        row for row in rows if row["port"] == endpoint.port and row["vlan"] == endpoint.vlan
    )
    receipt |= {
        "port": selected["port"],
        "vlan": selected["vlan"],
        "observed_at": selected["seen"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "unique": len(rows) == 1,
    }
print(
    json.dumps({"counts": counts, "receipt": receipt, "status": endpoint.status, "port": endpoint.port})
)
