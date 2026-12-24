"""Lab only: one lab switch read through CloudVision instead of SSH, and back: python -m lab.cloudvision_live

On the platform host. A simulated CloudVision (lab/cloudvision.py) serves lab-sw2's real configuration under a serial number
that only it uses, so the archive proves which way the switch was read. Everything is set back at the end.
"""

import base64
import subprocess
import time

import yaml

from tools.setup import steps
from tools.setup.services import ROOT, STATE, compose, gitea, inside, settings

SWITCH, ADDRESS, TOKEN, SERIAL = "lab-sw2", "172.31.0.12", "lab-token", "LABCV0000001"
WORK = STATE / "lab-cloudvision"
SETTINGS = ROOT / "inventory/onboarding.yml"
LOGIN = STATE / "oxidized/secrets/cloudvision"


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def docker(*command):
    return subprocess.run(
        ["docker", *command], check=False, capture_output=True, text=True
    ).stdout.strip()


def observed(file):
    answer = gitea().call("GET", f"/repos/network/observed-state/contents/{file}")
    return base64.b64decode(answer["content"]).decode()


def serial():
    return yaml.safe_load(observed(f"facts/{SWITCH}.yml"))["serial"]


def target():
    rows = inside(
        "oxidized", "cat", "/run/oxidized/home/router.db", check=False
    ).splitlines()  # empty after a restart
    return next((row.split(",")[2] for row in rows if row.startswith(SWITCH + ",")), "")


def until(ready, seconds=300):
    """Whether it became true. Asks for a fetch on the way, like a push does."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ready():
            return True
        inside(
            "oxidized",
            "curl",
            "-s",
            "-o",
            "/dev/null",
            f"http://127.0.0.1:8888/node/next/{SWITCH}.json",
            check=False,
        )
        time.sleep(10)
    return False


def restart():
    compose("restart", "oxidized", "oxidized-trigger")


def main():
    before, login = SETTINGS.read_text(), LOGIN.read_text()
    real = serial()
    password = (STATE / "lab/lab_ro_password").read_text().strip()
    answers, said = steps.ssh_answers(ADDRESS, "netops-ro", password, ["show running-config"])
    config = answers.get("show running-config", "").replace("\r", "")
    expect("lab-sw2 answers by SSH", f"hostname {SWITCH}" in config or said)
    config = config[config.index("! ") :]
    WORK.mkdir(mode=0o755, exist_ok=True)
    (WORK / "switch.cfg").write_text(config)
    docker("rm", "-f", "lab-cloudvision")
    network = settings.get("COMPOSE_PROJECT_NAME") + "_default"
    docker(
        *("run", "-d", "--name", "lab-cloudvision", "--network", network, "--user", "0"),
        *(
            "-v",
            f"{ROOT}:/src:ro",
            "-v",
            f"{WORK}:/work:ro",
            "-w",
            "/src",
            "--entrypoint",
            "sh",
            "netops/runner:dev",
            "-c",
        ),
        f'exec python -m lab.cloudvision "$(hostname -i)" 8443 {TOKEN} {SWITCH}=/work/switch.cfg',
    )
    try:
        time.sleep(5)
        url = docker("logs", "lab-cloudvision").splitlines()[0]
        pem = inside(
            *(
                "oxidized",
                "sh",
                "-c",
                'openssl s_client -connect "$1" < /dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256',
            ),
            *("sh", url.removeprefix("https://")),
        )
        LOGIN.write_text(
            f"export CLOUDVISION_URL={url}\nexport CLOUDVISION_TOKEN={TOKEN}\n"
            f"export CLOUDVISION_FINGERPRINT={pem.strip().partition('=')[2]}\n"
        )
        SETTINGS.write_text(before + f"read_from_cloudvision: [{SWITCH}]\n")
        restart()
        expect(
            "only the chosen switch goes through CloudVision",
            until(lambda: target() == "eoscloudvision"),
        )
        expect("its archive comes from CloudVision", until(lambda: serial() == SERIAL))
        expect(
            "NetBox's copy has the configuration",
            f"hostname {SWITCH}" in observed(f"configs/{SWITCH}.cfg"),
        )
        expect("without its secrets", "secret sha512 $" in observed(f"configs/{SWITCH}.cfg"), False)
        docker("stop", "lab-cloudvision")
        SETTINGS.write_text(before)
        expect(
            "without the line it is read by SSH again",
            until(lambda: target() == "eos" and serial() == real),
        )
    finally:
        SETTINGS.write_text(before)
        LOGIN.write_text(login)
        docker("rm", "-f", "lab-cloudvision")
        restart()
    print("CLOUDVISION PASSED")


if __name__ == "__main__":
    main()
