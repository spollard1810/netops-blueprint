"""Offline projection microbenchmark. No device, database or controller connections."""

import json
from datetime import UTC, datetime
from statistics import median
from time import perf_counter

from netops_tracker.fleet import Fleet


def run():
    stamp = datetime.now(UTC).isoformat()
    rows = []
    for i in range(10000):
        switch = i % 1300
        recorder = f"nvr-{i // 100:03}"
        rows.append(
            {
                "recorder": recorder,
                "external_id": str(i),
                "name": f"{recorder}.camera-{i:04}",
                "mac": f"02:ff:00:00:{i // 256:02x}:{i % 256:02x}",
                "address": f"10.5.{i // 250}.{i % 250 + 1}",
                "issues": [],
                "match": "Netdisco IP",
                "http_enabled": False,
                "serial": f"LAB-{i}",
                "poe": {"status": "deliveringPower", "discovery": stamp},
                "last": {
                    "device": f"sw-{switch:04}",
                    "port": f"Ethernet{i // 1300 + 1}",
                    "seen": stamp,
                    "vlan": "20",
                    "stale": False,
                    "active": True,
                },
            }
        )
    start = perf_counter()
    fleet = Fleet(rows)
    print("projection_ms", round((perf_counter() - start) * 1000, 2))
    assert len({r["last"]["device"] for r in rows}) == 1300
    for search, total in [
        ("", 10000),
        ("nvr-063.", 100),
        ("02ff.0000.270f", 1),
        ("sw-0003", 8),
        ("nothing", 0),
    ]:
        times = []
        for _ in range(10):
            start = perf_counter()
            page = fleet.page(q=search)
            payload = json.dumps(page).encode()
            times.append((perf_counter() - start) * 1000)
        assert page["total"] == total and len(page["results"]) == min(total, 50)
        print(
            search or "first page",
            "rows",
            total,
            "bytes",
            len(payload),
            "median_ms",
            round(median(times), 3),
        )
    assert fleet.page(offset=9950)["results"][-1]["external_id"] == "9999"


if __name__ == "__main__":
    run()
