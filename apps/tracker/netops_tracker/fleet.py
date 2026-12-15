"""One immutable inventory projection per collection cycle, not per browser."""

from bisect import bisect_left
from datetime import UTC, datetime

from netops_inventory.netdisco import mac


def recent(row):
    last = row["last"]
    return bool(
        last
        and last["active"]
        and not last["stale"]
        and "no recent MAC observation" not in row["issues"]
    )


class Fleet:
    def __init__(self, rows):
        self.checked = datetime.now(UTC).isoformat()
        self.rows = sorted(rows, key=lambda r: (r["name"].lower(), r["recorder"], r["external_id"]))
        self.names = [r["name"].lower() for r in self.rows]
        self.by_mac = {r["mac"]: i for i, r in enumerate(self.rows) if r["mac"]}
        self.search = []
        self.filters = {"attention": set(), "recent": set(), "unmapped": set(), "missing": set()}
        for i, r in enumerate(self.rows):
            loc = r["last"] or {}
            self.search.append(
                "\0".join(
                    str(v).lower()
                    for v in (
                        r["name"],
                        r["mac"],
                        r["address"],
                        loc.get("device"),
                        loc.get("port"),
                        loc.get("vlan"),
                    )
                    if v is not None
                )
            )
            if r["issues"]:
                self.filters["attention"].add(i)
            if recent(r):
                self.filters["recent"].add(i)
            if not r["mac"]:
                self.filters["unmapped"].add(i)
            if not loc.get("seen"):
                self.filters["missing"].add(i)
        indexes = range(len(rows))
        self.orders = {
            "name": indexes,
            "mac": sorted(indexes, key=lambda i: self.rows[i]["mac"] or "~"),
            "seen": sorted(
                indexes, key=lambda i: (self.rows[i]["last"] or {}).get("seen") or "", reverse=True
            ),
        }
        self.counts = {"all": len(rows), **{k: len(v) for k, v in self.filters.items()}}

    def page(self, *, q="", sort="name", state="all", offset=0, limit=50):
        order = self.orders[sort]
        search = q.strip().lower()
        if search:
            try:
                index = self.by_mac.get(mac(search))
            except ValueError:
                start = bisect_left(self.names, search)
                if (
                    search.endswith(".")
                    and sort == "name"
                    and start < len(self.names)
                    and self.names[start].startswith(search)
                ):
                    order = range(start, bisect_left(self.names, search + "\U0010ffff"))
                else:
                    order = [i for i in order if search in self.search[i]]
            else:
                order = [] if index is None else [index]
        if state != "all":
            subset = self.filters[state]
            order = [i for i in order if i in subset]
        return {
            "checked": self.checked,
            "total": len(order),
            "counts": self.counts,
            "offset": offset,
            "results": [self.rows[i] for i in order[offset : offset + limit]],
        }
