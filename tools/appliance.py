"""Host-side commands behind `netopsctl` (run from the installation directory)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import requests
import yaml

from netops_inventory.model import identifier

from . import environment, identity, provision_apps, synchronize
from .identity import STATE

# Web endpoints behind Caddy (deploy/compose/caddy/Caddyfile) and the path that proves each one works.
ENDPOINTS = {
    "netbox": "login/",
    "gitea": "api/healthz",
    "netdisco": "health",
    "semaphore": "api/ping",
}


def verify():
    status = identity.custody()
    if status["sealed"]:
        raise RuntimeError(
            "OpenBao is locked: restart it; if it stays locked, OPENBAO_SEAL_KEY is wrong"
        )
    print("OpenBao unsealed")
    with requests.Session() as session:
        session.trust_env = False
        for name, path in ENDPOINTS.items():
            result = session.get(
                f"https://{name}.netops.internal:8443/{path}",
                verify=str(identity.CADDY_ROOT),
                allow_redirects=False,
                timeout=12,
            )
            if result.status_code != 200:
                raise RuntimeError(f"{name} HTTP {result.status_code}")
            if name == "netdisco" and (result.json()["db"] != "ok" or not result.json()["workers"]):
                raise RuntimeError("Netdisco backend unavailable")
            print("HTTPS ready:", name)
    if not (STATE / "netbox-reader.json").exists():
        raise ValueError("NetBox data source not provisioned")


def main(command, *args):
    cfg = synchronize.configuration()
    if command == "environment":
        if args and args[0] == "validate" and len(args) == 2:
            print(json.dumps(environment.describe(synchronize.configuration(Path(args[1]))), indent=2))
        elif args == ("example",):
            print(environment.SAMPLE.read_text(), end="")
        else:
            raise ValueError("environment example | validate FILE")
    elif command == "initialize":
        provision_apps.initialize()
    elif command == "configure":
        if len(args) != 1:
            raise ValueError("configure requires a JSON or YAML source configuration path")
        synchronize.install_config(Path(args[0]))
        subprocess.run(["bash", "automation/enable-sync.sh"], check=True)
        synchronize.run(synchronize.configuration())
    elif command == "site-plan":
        from .site_policy import main as site_plan

        site_plan(args)
    elif command == "sync":
        synchronize.run(cfg)
    elif command == "reports":
        if len(args) != 1:
            raise ValueError("specify one source name")
        print((synchronize.PUBLISHED / (identifier(args[0]) + ".json")).read_text())
    elif command in ("verify", "doctor", "status", "sources"):
        if command != "sources":
            verify()
        if command == "doctor":
            free = shutil.disk_usage(".").free // 2**30
            print("Disk free GiB:", free)
            if free < 20:
                raise RuntimeError("less than 20 GiB available")
        for name, source in cfg["sources"].items():
            status = STATE / "results" / (name + ".json")
            print(
                name,
                source["kind"],
                "disabled"
                if not source.get("enabled")
                else status.read_text()
                if status.exists()
                else "not collected",
            )
        if (STATE / "last-publication").exists():
            print("NetBox last publication:", (STATE / "last-publication").read_text())
    else:
        raise ValueError("unknown command")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (
        KeyError,
        ValueError,
        AttributeError,
        TypeError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        requests.RequestException,
        yaml.YAMLError,
    ) as exc:
        print(
            "Operation stopped:",
            type(exc).__name__,
            "— check the reviewed settings, status and service permissions.",
            file=sys.stderr,
        )
        sys.exit(1)
