"""Lab only: one lab switch read through CloudVision instead of SSH, and back: python -m lab.cloudvision_live

In a disposable guest. A simulated CloudVision (lab/cloudvision.py) on the lab's network serves lab-sw2's real configuration
under a serial number that only it uses, so the archive proves which way the switch was read. Everything is set back at the
end; an installation that has a CloudVision login already is left alone.
"""

import base64
import shutil
import subprocess
import time

import yaml

from lab import release_review
from tools.setup import steps
from tools.setup.services import ROOT, STATE, Vault, compose, gitea, inside

release_review.lab()

SWITCH, TOKEN, SERIAL = "lab-sw2", "lab-token", "LABCV0000001"
HERE = "172.31.0.251"  # the simulated CloudVision
WORK = STATE / "lab-cloudvision"
SETTINGS = "inventory/onboarding.yml"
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
    before, login = release_review.merged(SETTINGS), LOGIN.read_text()
    stored = login.strip() or Vault().get("cloudvision/read")
    expect("no CloudVision login is stored here", bool(stored), False)
    real = serial()
    password = (STATE / "lab/lab_ro_password").read_text().strip()
    address = release_review.SWITCHES[SWITCH]
    answers, said = steps.ssh_answers(address, "netops-ro", password, ["show running-config"])
    config = answers.get("show running-config", "").replace("\r", "")
    expect(f"{SWITCH} answers by SSH", f"hostname {SWITCH}" in config or said)
    config = config[config.index("! ") :]
    docker("rm", "-f", "lab-cloudvision")
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(mode=0o700)
    try:
        through(config, before, real)
    finally:
        # The proposal last: it needs Gitea and can fail.
        LOGIN.write_text(login)
        docker("rm", "-f", "lab-cloudvision")
        shutil.rmtree(WORK)
        if release_review.merged(SETTINGS) != before:
            release_review.propose({SETTINGS: before}, f"Lab: read {SWITCH} by SSH again")
        restart()
    print("CLOUDVISION PASSED")


def through(config, before, real):
    """Read the switch through the stand-in, which has `config`; and by SSH once the setting says so again."""
    (WORK / "switch.cfg").write_text(config)
    docker(
        *("run", "-d", "--name", "lab-cloudvision", "--network", "netops-mgmt", "--ip", HERE),
        *("--user", "0"),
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
        f"exec python -m lab.cloudvision {HERE} 8443 {TOKEN} {SWITCH}=/work/switch.cfg",
    )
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
    chosen = {SETTINGS: before + f"read_from_cloudvision: [{SWITCH}]\n"}
    release_review.propose(chosen, f"Lab: read {SWITCH} through CloudVision")
    restart()
    expect(
        "only the chosen switch goes through CloudVision", until(lambda: target() == "eoscloudvision")
    )
    expect("its archive comes from CloudVision", until(lambda: serial() == SERIAL))
    expect(
        "NetBox's copy has the configuration",
        f"hostname {SWITCH}" in observed(f"configs/{SWITCH}.cfg"),
    )
    expect("without its secrets", "secret sha512 $" in observed(f"configs/{SWITCH}.cfg"), False)
    docker("stop", "lab-cloudvision")
    release_review.propose({SETTINGS: before}, f"Lab: read {SWITCH} by SSH again")
    expect(
        "without the line it is read by SSH again",
        until(lambda: target() == "eos" and serial() == real),
    )


if __name__ == "__main__":
    main()
