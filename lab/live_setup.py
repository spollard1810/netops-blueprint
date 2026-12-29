"""Lab only, in a disposable guest right after `sh setup.sh install`: python -m lab.live_setup VEOS_IMAGE_DIR

Gives the guest a network, for the *_live scripts: the five lab switches (lab/devices/compose.yaml) and a simulated SolarWinds
that lists them. Then the platform is set up with them through the steps of `sh setup.sh onboard`, and gets two people, the
switches' SSH host keys and the login for pushes. Every password is made here and stays in the guest's state/lab. About 25
minutes, most of it booting switches and waiting for the normal schedules.
"""

import json
import os
import secrets
import subprocess
import sys
import time
from unittest.mock import patch

import yaml

from lab import release_review
from tools.setup import services, steps
from tools.setup.services import ROOT, STATE, Jobs, Vault, compose, inside, netbox, save

release_review.guard()
LAB = STATE / "lab"
PASSWORDS = ("lab_admin_password", "lab_ro_password", "lab_rw_password", "lab_snmp_community")
NETWORK = str(release_review.NETWORK)
SOLARWINDS = "172.31.0.250"
MODELS = {"eos": "Arista vEOS", "ios": "Cisco Catalyst 9300-24T"}


def run(*command, **more):
    return subprocess.run(command, cwd=ROOT, check=True, text=True, **more)


def password(name):
    return (LAB / name).read_text().strip()


def network():
    """The lab switches have fixed addresses, so their network gets this range instead of one that Docker chose."""
    known = json.loads(run("docker", "network", "inspect", "netops-mgmt", capture_output=True).stdout)
    if known[0]["IPAM"]["Config"][0]["Subnet"] == NETWORK:
        return
    parts = json.loads(compose("config", "--format", "json"))["services"]
    on_it = [name for name, part in parts.items() if "mgmt" in (part.get("networks") or {})]
    on_it += [
        name
        for name, part in parts.items()
        if part.get("network_mode", "").removeprefix("service:") in on_it
    ]
    compose("rm", "-sf", *on_it)
    run("docker", "network", "rm", "netops-mgmt", stdout=subprocess.DEVNULL)
    run(*("docker", "network", "create", "--subnet", NETWORK, "netops-mgmt"), stdout=subprocess.DEVNULL)
    compose("up", "-d", "--wait", "--wait-timeout", "600")


def switches(images):
    """Start them and wait until each answers SSH."""
    for name in PASSWORDS:
        save(LAB / name, "Lab" + secrets.token_hex(10))
    where = os.environ | {"VEOS_IMAGE_DIR": images, "LAB_SECRETS": str(LAB)}
    lab = ("docker", "compose", "-f", "lab/devices/compose.yaml")
    # One of each kind first: the others use the same image, and Docker cannot make one image several times at once.
    run(*lab, "build", "lab-sw1", "lab-host-user1", "lab-ios1", env=where)
    run(*lab, "up", "-d", env=where)
    end = time.monotonic() + 1200
    for name, address in release_review.SWITCHES.items():
        while not subprocess.run(["ssh-keyscan", "-T", "5", address], capture_output=True).stdout:
            if time.monotonic() > end:
                raise SystemExit(f"FAIL {name} does not answer SSH: docker logs {name}")
            time.sleep(10)
        print("ok  ", name, "answers", flush=True)
    time.sleep(90)  # a new EOS saves its configuration in its own form a minute after it started


def solarwinds():
    """A simulated SolarWinds (lab/swis.py) on the lab's network, with a certificate of its own like a real one: its login and
    the fingerprint somebody would compare."""
    folder = LAB / "solarwinds"
    folder.mkdir(mode=0o700)
    rows = yaml.safe_load((ROOT / "lab/devices/inventory.yml").read_text("utf-8"))
    nodes = [
        {
            "NodeID": int(row["source_id"]),
            "IPAddress": row["address"],
            "Caption": row["name"],
            "SysName": f"{row['name']}.example.net",
            "MachineType": MODELS[row["platform"]],
            "custom": {"Site": row["site"]},
        }
        for row in rows
    ]
    (folder / "nodes.json").write_text(json.dumps(nodes))
    made = ("-x509", "-newkey", "rsa:2048", "-nodes", "-days", "7", "-subj", "/CN=SolarWinds-Orion")
    name = ("-addext", f"subjectAltName=IP:{SOLARWINDS}")
    files = ("-keyout", str(folder / "key.pem"), "-out", str(folder / "cert.pem"))
    run("openssl", "req", *made, *name, *files, capture_output=True)
    login = {"SWIS_USER": "import", "SWIS_PASSWORD": secrets.token_hex(20)}
    run(
        *("docker", "run", "-d", "--name", "lab-solarwinds", "--restart", "unless-stopped"),
        *("--network", "netops-mgmt", "--ip", SOLARWINDS, "--memory", "256m", "--user", "0"),
        *("-e", "SWIS_USER", "-e", "SWIS_PASSWORD", "-e", "PYTHONPATH=/repo", "-w", "/repo"),
        *("-v", f"{ROOT}:/repo:ro", "-v", f"{folder}:/sim:ro", "--entrypoint", "python"),
        *("netops/runner:dev", "-m", "lab.swis"),
        *("/sim/nodes.json", "/sim/cert.pem", "/sim/key.pem"),
        env=os.environ | login,
        stdout=subprocess.DEVNULL,
    )
    shown = ("openssl", "x509", "-in", str(folder / "cert.pem"), "-noout", "-fingerprint", "-sha256")
    fingerprint = run(*shown, capture_output=True).stdout.strip().partition("=")[2]
    time.sleep(3)
    return {
        "server": SOLARWINDS,
        "kind": "password",
        "username": login["SWIS_USER"],
        "password": login["SWIS_PASSWORD"],
        "fingerprint": fingerprint,
    }


def onboard(source):
    """The answers somebody would give. Every setting is approved by the lab's reviewer."""
    steps.Import.wait = 480  # lab-ios1 answers no SNMP, so this is always waited for
    given = {
        "networks": {"networks": NETWORK},
        "solarwinds": source,
        "mapping": {},
        "devices": {"names": []},
        "logins": {
            "snmp": "v2c",
            "community": password("lab_snmp_community"),
            "ssh_user": "netops-ro",
            "ssh_password": password("lab_ro_password"),
        },
        "import": {"bounds_solarwinds": "1, 10", "account": release_review.operator()},
        "start": {"alone": True, "account": release_review.operator()},
    }

    def approved(files, title, say=print, timeout=1500):
        # The lab's two people come along: another proposal would be checked twice as well.
        access = release_review.with_people(release_review.merged(release_review.ACCESS))
        release_review.propose(files | {release_review.ACCESS: access}, title)

    with (
        patch.object(services, "publish", approved),
        # The first step refuses a network that Docker has on this server, which only the lab's is.
        patch.object(steps, "_docker_networks", return_value=None),
    ):
        if steps.unattended(given):
            raise SystemExit("FAIL the onboarding stopped, see above")


def people():
    """Accounts in NetBox for the lab's two people. automation/access.yml says what they may do, as for everybody."""
    for roles in release_review.PEOPLE.values():
        for account in roles.values():
            body = {"username": account, "password": release_review.new_password()}
            netbox().call("POST", "users/users/", body)
    services.reviewed("netbox-access.sh", lambda *shown: None)


def trust():
    """The login for pushes, and the host keys of the switches that were just made here."""
    Vault().put(
        "devices/write",
        username="netops-rw",
        password=password("lab_rw_password"),
        known_hosts="# lab/devices/trust.sh",
    )
    run("sh", "lab/devices/trust.sh")
    services.reviewed(
        "standards-objects.sh", lambda *shown: None
    )  # the sites exist now, so their values can be assigned
    Jobs().run("NetOps automatic", "hardware")
    listed = yaml.safe_load(inside("worker", "cat", "/srv/inventory/devices.yml"))
    missing = release_review.SWITCHES.keys() - {row["name"] for row in listed}
    if missing:
        raise SystemExit(f"FAIL not in NetBox's device list: {', '.join(sorted(missing))}")


def main(images):
    if LAB.exists():
        raise SystemExit(f"{LAB} exists: this guest has its switches already")
    LAB.mkdir(mode=0o700)
    network()
    switches(images)
    onboard(solarwinds())
    people()
    trust()
    release_review.lab()
    print("LAB READY")


if __name__ == "__main__":
    main(*sys.argv[1:])
