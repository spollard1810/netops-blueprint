"""Analysis of reviewed service paths, not inferred cable or routing state."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta

from netops_inventory.model import identifier, label
from netops_inventory.netdisco import mac


def _fresh(value, now):
    if not value:
        return False
    observed = datetime.fromisoformat(value)
    return observed.tzinfo is not None and timedelta(0) <= now - observed <= timedelta(minutes=15)


def _reachable(edges, roots, excluded=None):
    pending = list(roots)
    reached = set()
    while pending:
        name = pending.pop()
        if name != excluded and name not in reached:
            reached.add(name)
            pending.extend(edges.get(name, ()))
    return reached


def report(devices, policy, snapshot, target, now):
    site = identifier(policy["site"])
    if snapshot["complete"] is not True or not _fresh(snapshot["captured"], now):
        raise ValueError("need a complete fresh snapshot")
    scope = {d.name: d for d in devices if d.site == site}
    if set(scope) != snapshot["devices"].keys() or target not in scope:
        raise ValueError("inventory scope mismatch")
    roots = set(policy["roots"])
    if not roots or not roots <= scope.keys():
        raise ValueError("unapproved site roots")
    edges = defaultdict(set)
    parents = defaultdict(set)
    for parent, child in policy["paths"]:
        if parent not in scope or child not in scope or child in roots or parent == child:
            raise ValueError("invalid site path")
        edges[parent].add(child)
        parents[child].add(parent)
    reached = _reachable(edges, roots)
    if reached != scope.keys():
        raise ValueError("site has uncovered devices")
    # Kahn traversal rejects loops even if another path reaches a root.
    pending = list(roots)
    remaining = Counter({k: len(v) for k, v in parents.items()})
    while pending:
        for child in edges[pending.pop()]:
            remaining[child] -= 1
            if not remaining[child]:
                pending.append(child)
    if +remaining:
        raise ValueError("cyclic service path")
    affected = reached - _reachable(edges, roots, target)
    alternate = _reachable(edges, [target]) - affected
    health = Counter()
    capacity = Counter()
    exceptions = []
    good = set()
    for name, row in snapshot["devices"].items():
        if not _fresh(row["checked"], now):
            health["stale"] += 1
            exceptions.append(name)
            continue
        state = row["state"]
        if state not in {"up", "down", "unknown"}:
            raise ValueError("unrecognized status")
        health[state] += 1
        if state != "up":
            exceptions.append(name)
            continue
        good.add(name)
        for metric in ("ports", "poe_watts"):
            if metric not in row:
                continue
            used, total = row[metric]
            if any(type(v) is not int for v in (used, total)) or not 0 <= used <= total or not total:
                raise ValueError("invalid usage sample")
            capacity[metric + "_used"] += used
            capacity[metric + "_total"] += total
            capacity[metric + "_reporting"] += 1
            if used * 100 >= total * 85:
                exceptions.append(name)
    by_ip = {d.address: d for d in scope.values()}
    active = defaultdict(set)
    unverified = set()
    names = {}
    for record in snapshot["endpoints"]:
        key = mac(record["mac"])
        if key in names or record["site"] != site:
            raise ValueError("ambiguous endpoint or mismatched physical site")
        names[key] = label(record["name"])
    for row in snapshot["nodes"]:
        if row["active"] is not True:
            continue
        key = mac(row["mac"])
        device = by_ip.get(row["switch"])
        if device is None:
            unverified.add(key)
            continue
        if row["port"] in device.transit_ports or not _fresh(row["seen"], now):
            active.setdefault(key, set())
            continue
        if device.name not in good or device.platform in {"aruba-wlc", "aruba-ap"}:
            unverified.add(key)
        active[key].add((device.name, label(row["port"])))
    endpoints, review, redundant = [], [], []
    for key in sorted(names.keys() | active.keys() | unverified):
        item = {"mac": key, "name": names.get(key)}
        if len(active[key]) != 1 or key in unverified:
            review.append(item)
            continue
        switch, port = next(iter(active[key]))
        item.update(switch=switch, port=port)
        if switch in affected:
            endpoints.append(item)
        elif switch in alternate:
            redundant.append(item)
    return {
        "site": site,
        "as_of": snapshot["captured"],
        "target": target,
        "health": dict(health),
        "capacity": dict(capacity),
        "attention": sorted(set(exceptions)),
        "lost_path": sorted(affected),
        "alternate_path": sorted(alternate),
        "at_risk": endpoints,
        "verify_redundancy": redundant,
        "unresolved_site_endpoints": review,
        "dependencies": {child: next(iter(p)) for child, p in parents.items() if len(p) == 1},
    }
