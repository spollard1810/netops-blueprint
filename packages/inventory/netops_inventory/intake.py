"""SolarWinds export → review queue. Never produce executable inventory or open a session."""

import argparse
import json
import os
import re
from collections import Counter
from ipaddress import ip_address
from pathlib import Path

from .model import inventory, label, load
from .source import endpoint, request


def snapshot():
    """One bounded SWIS snapshot with a matching independent count; never contact a node."""
    url = endpoint("SWIS_URL") + "/SolarWinds/InformationService/v3/Json/Query"
    auth = (os.environ["SWIS_USER"], os.environ["SWIS_PASSWORD"])

    def query(statement, **params):
        return request("POST", url, auth=auth, json={"query": statement, "parameters": params}).json()[
            "results"
        ]

    total = query("SELECT COUNT(NodeID) AS Total FROM Orion.Nodes")[0]["Total"]
    result = []
    cursor = 0
    while len(result) < total:
        batch = query(
            "SELECT TOP 500 NodeID, IPAddress, Caption, MachineType FROM Orion.Nodes WHERE NodeID > @cursor ORDER BY NodeID",
            cursor=cursor,
        )
        if not batch or any(int(row["NodeID"]) <= cursor for row in batch):
            raise ValueError("incomplete SolarWinds result")
        cursor = int(batch[-1]["NodeID"])
        result.extend(batch)
    if (
        len(result) != total
        or query("SELECT COUNT(NodeID) AS Total FROM Orion.Nodes")[0]["Total"] != total
    ):
        raise ValueError("inventory changed; rerun the review")
    return result


def assess(rows, approved):
    if isinstance(rows, dict):
        if set(rows) != {"results"}:
            raise ValueError("combine all export pages before review")
        rows = rows["results"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty SolarWinds export")
    known = {d.source_id: d for d in approved}
    owners = {d.address: d.source_id for d in approved}
    pending = []
    ids = set()
    for item in rows:
        key = str(item["NodeID"])
        if not re.fullmatch("[1-9][0-9]{0,9}", key) or key in ids:
            raise ValueError("missing, duplicate or invalid NodeID")
        ids.add(key)
        address = item.get("IPAddress")
        try:
            if not isinstance(address, str) or "%" in address:
                raise ValueError
            ip = ip_address(address)
            if ip.is_loopback or ip.is_multicast or ip.is_link_local or ip.is_unspecified:
                raise ValueError
            address = str(ip)
        except ValueError:
            address = None
        pending.append(
            {
                "node_id": key,
                "caption": label(item.get("Caption") or key, 255),
                "reported_ip": address,
                "machine_type": label(item.get("MachineType") or "unknown", 255),
            }
        )
    counts = Counter(r["reported_ip"] for r in pending)
    for row in pending:
        key, ip = row["node_id"], row["reported_ip"]
        if not ip or counts[ip] > 1 or owners.get(ip, key) != key:
            row["review"] = "address-conflict"
        elif key not in known:
            row["review"] = "new"
        elif known[key].address != ip:
            row["review"] = "changed-address"
        else:
            row["review"] = "known-mapping"
    return {"candidates": pending, "not_in_export": sorted(known.keys() - ids)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, nargs="?")
    parser.add_argument("--swis", action="store_true", help="read all visible Orion.Nodes for review")
    parser.add_argument("--approved", type=Path)
    args = parser.parse_args()
    if bool(args.export) == args.swis:
        parser.error("select one export file or --swis")
    rows = snapshot() if args.swis else load(args.export)
    print(json.dumps(assess(rows, inventory(args.approved) if args.approved else []), indent=2))
