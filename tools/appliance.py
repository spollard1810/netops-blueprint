"""Local CLI for the fresh Ubuntu installation only."""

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


def verify(config):
    if identity.vault("sys/seal-status")["sealed"]:
        raise RuntimeError("Vault sealed: unseal in Vault UI")
    print("Vault unsealed; machine TLS verified")
    if config["controllers"]:
        # The actual AWX job uses this service DNS name via cluster DNS.
        response = subprocess.run(
            [
                "curl",
                "-sS",
                "--max-time",
                "8",
                "--noproxy",
                "*",
                "--resolve",
                "netops-machine.awx.svc.cluster.local:18448:10.42.0.1",
                "--cacert",
                "state/identity/awx/ca.crt",
                "--cert",
                "state/identity/awx/client.crt",
                "--key",
                "state/identity/awx/client.key",
                "https://netops-machine.awx.svc.cluster.local:18448/api/dcim/sites/",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        if response.stdout not in ("401", "403"):
            raise RuntimeError("NetBox machine gateway must require an additional token")
    for port, path in [(18444, "login/"), (18445, "api/healthz"), (18446, "health"), (18200, "ui/")] + (
        [(18447, "api/v2/ping/")] if config["controllers"] else []
    ):
        with requests.Session() as session:
            session.trust_env = False
            req = requests.Request("GET", f"https://{config['hostname']}:{port}/{path}").prepare()
            result = session.send(
                req, verify=str(identity.BASE / "web/ca.crt"), allow_redirects=False, timeout=12
            )
            if result.status_code != 200:
                raise RuntimeError(f"gateway {port} HTTP {result.status_code}")
            if port == 18446 and (result.json()["db"] != "ok" or not result.json()["workers"]):
                raise RuntimeError("Netdisco backend unavailable")
            print("HTTPS ready:", port)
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
            if "profiles" not in cfg:
                raise ValueError("run netopsctl environment example then configure the reviewed file")
            environment.command(cfg, args)
    elif command == "initialize":
        identity.initialize(cfg)
        provision_apps.initialize(cfg)
    elif command == "configure":
        if len(args) != 1:
            raise ValueError("configure requires a JSON or YAML source configuration path")
        synchronize.install_config(Path(args[0]))
        subprocess.run(["bash", "automation/enable-sync.sh"], check=True)
        synchronize.run(synchronize.configuration())
    elif command == "site-plan":
        from .site_policy import main as site_plan

        site_plan(args)
    elif command == "poller":
        from . import poller

        poller.control(*args)
    elif command == "sync":
        synchronize.run(cfg)
    elif command == "start":
        identity.compose("up", "-d")
        identity.unseal()
    elif command == "stop":
        identity.compose("stop")
    elif command == "retire-bootstrap" and args == ("--verified-external-quorum",):
        identity.retire_bootstrap()
    elif command == "unseal":
        identity.unseal()
    elif command == "reports":
        if len(args) != 1:
            raise ValueError("specify one source name")
        print((synchronize.PUBLISHED / (identifier(args[0]) + ".json")).read_text())
    elif command == "certs":
        for path in identity.BASE.glob("*/*.crt"):
            print(path, identity.ssl("x509", "-in", path, "-noout", "-enddate").decode().strip())
    elif command in ("verify", "doctor", "status", "sources"):
        if command != "sources":
            verify(cfg)
        if command == "doctor":
            free = shutil.disk_usage("/srv/netops").free // 2**30
            print("Disk free GiB:", free)
            if free < 20:
                raise RuntimeError("less than 20 GiB available")
            for cert in identity.BASE.glob("*/*.crt"):
                identity.ssl("x509", "-checkend", "604800", "-noout", "-in", cert)
            print("Certificates valid beyond 7 days")
        binding = STATE / "poller.json"
        controller = json.loads(binding.read_text()) if binding.exists() else {}
        for name, source in cfg["sources"].items():
            if name == controller.get("source"):
                print(
                    name, "AWX job template", controller["job"], "schedule", controller.get("schedule")
                )
                continue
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
