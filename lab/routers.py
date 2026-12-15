"""Thirteen FRRouting control planes; no privileged containers or host forwarding."""

import json
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent / "generated"
IMAGE = "quay.io/frrouting/frr:10.4.1@sha256:97a281a1473cae1f762ceab87cbcc53a2e102053877421e8b4606422aae45442"
NODES = range(1, 14)


def address(i):
    return f"198.18.77.{i + 10}"


def peers(i):
    return NODES[1:] if i == 1 else (1,)


def generate():
    BASE.mkdir(exist_ok=True)
    services = {}
    (BASE / "vtysh.conf").write_text("service integrated-vtysh-config\n")
    for i in NODES:
        name = f"r{i:02}"
        config = [
            "ip prefix-list LAB seq 5 permit 203.0.113.0/24 ge 32",
            f"hostname {name}",
            f"router bgp {65000 + i}",
            f" bgp router-id {address(i)}",
            " no bgp network import-check",
        ]
        for j in peers(i):
            config.extend(
                [
                    f" neighbor {address(j)} remote-as {65000 + j}",
                    f" neighbor {address(j)} port 1179",
                    f" neighbor {address(j)} timers connect 3",
                    f" neighbor {address(j)} disable-connected-check",
                ]
            )
        config.extend(
            [
                " address-family ipv4 unicast",
                f"  network 203.0.113.{i}/32",
                *(
                    f"  neighbor {address(j)} prefix-list LAB {direction}"
                    for j in peers(i)
                    for direction in ("in", "out")
                ),
                " exit-address-family",
                "exit",
                "end",
            ]
        )
        (BASE / f"{name}.conf").write_text("\n".join(config) + "\n", encoding="ascii")
        services[name] = {
            "image": IMAGE,
            "hostname": name,
            "user": "100:101",
            "mem_limit": "128m",
            "cpus": 0.25,
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "pids_limit": 32,
            "tmpfs": [
                f"{path}:uid=100,gid=101,mode=0750,size=1m"
                for path in ("/run/frr", "/var/tmp/frr", "/var/lib/frr", "/tmp")
            ],
            "networks": {"fabric": {"ipv4_address": address(i)}},
            "entrypoint": [
                "/usr/lib/frr/bgpd",
                "-S",
                "-Z",
                "-n",
                "-p",
                "1179",
                "-f",
                "/etc/frr/frr.conf",
            ],
            "volumes": [f"./{name}.conf:/etc/frr/frr.conf:ro", "./vtysh.conf:/etc/frr/vtysh.conf:ro"],
            "healthcheck": {
                "test": ["CMD", "vtysh", "-d", "bgpd", "-c", "show bgp summary json"],
                "interval": "10s",
                "timeout": "3s",
                "retries": 4,
            },
            "logging": {"driver": "local", "options": {"max-size": "2m", "max-file": "2"}},
        }
    fabric = {"internal": True, "ipam": {"config": [{"subnet": "198.18.77.0/24"}]}}
    (BASE / "compose.json").write_text(
        json.dumps({"services": services, "networks": {"fabric": fabric}}, indent=2)
    )


def collect():
    rows = []
    for i in NODES:
        name = f"r{i:02}"
        prefix = [
            "docker",
            "compose",
            "-p",
            "netops-frr",
            "-f",
            str(BASE / "compose.json"),
            "exec",
            "-T",
            name,
            "vtysh",
            "-d",
            "bgpd",
            "-c",
        ]
        result = json.loads(subprocess.check_output([*prefix, "show bgp summary json"], timeout=10))[
            "ipv4Unicast"
        ]
        observed = result["peers"]
        expected = {address(j) for j in peers(i)}
        if (
            result["routerId"] != address(i)
            or result["as"] != 65000 + i
            or set(observed) != expected
            or any(
                observed[address(j)]["state"] != "Established"
                or observed[address(j)]["remoteAs"] != 65000 + j
                for j in peers(i)
            )
        ):
            raise RuntimeError(f"{name}: unexpected BGP identity or adjacencies")
        routes = json.loads(
            subprocess.check_output([*prefix, "show bgp ipv4 unicast json"], timeout=10)
        )["routes"]
        if set(routes) != {f"203.0.113.{j}/32" for j in NODES}:
            raise RuntimeError(f"{name}: expected {len(NODES)} lab routes, got {len(routes)}")
        version = subprocess.check_output(
            [*prefix, "show version"], text=True, timeout=10
        ).splitlines()[0]
        rows.append(
            {
                "name": name,
                "address": result["routerId"],
                "asn": result["as"],
                "version": version,
                "peers": sorted(observed),
                "routes": sorted(routes),
            }
        )
    (BASE / "observed.json").write_text(json.dumps(rows, indent=2))
    labels = {row["address"]: row["name"] for row in rows}
    lines = ["flowchart LR"]
    for row in rows:
        lines.append(f'    {row["name"]}["{row["name"]} AS{row["asn"]}"]')
        for peer in row["peers"]:
            if row["name"] < labels[peer]:
                lines.append(f"    {row['name']} -. eBGP .- {labels[peer]}")
    (BASE / "bgp.mmd").write_text("\n".join(lines) + "\n")
    print(len(rows), "routers,", sum(len(r["peers"]) for r in rows) // 2, "established eBGP sessions")


if __name__ == "__main__":
    if sys.argv[1:] == ["generate"]:
        generate()
    elif sys.argv[1:] == ["collect"]:
        collect()
    else:
        raise SystemExit("usage: python3 lab/routers.py generate|collect")
