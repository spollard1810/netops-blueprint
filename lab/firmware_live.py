"""Lab only, on the platform host: python -m lab.firmware_live IMAGE [SWITCH]

IMAGE: an Arista image in another version than the lab switches have; its name must hold the version (vEOS-lab-4.23.9.swi). The
switch gets it, restarts with it, and goes back to the one it had; so does the setting which version is wanted. About twenty
minutes; the hosts behind it are off meanwhile. SWITCH is a lab switch: it gets a synthetic change window.
"""

import re
import shutil
import sys
from hashlib import file_digest
from pathlib import Path

from lab import release_review
from lab.handover_live import change_window, digest, expect, jobs, on_switch
from tools.setup.services import STATE

CHOSEN = "inventory/firmware.yml"


def main(image, switch="lab-sw2"):
    if switch not in release_review.SWITCHES or not switch.startswith(("lab-core", "lab-sw", "lab-br")):
        raise SystemExit(f"{switch} is no Arista of the lab: {', '.join(release_review.SWITCHES)}")
    image = Path(image)
    version = re.search(r"\d+\.\d+\.\d+\w*", image.name)[0]
    stored = STATE / "firmware" / image.name
    shutil.copyfile(image, stored)
    stored.chmod(0o644)
    with stored.open("rb") as file:
        checksum = file_digest(file, "sha512").hexdigest()
    before = release_review.merged(CHOSEN) or "{}\n"
    rule = f"vEOS: {{version: {version}, file: {image.name}, sha512: {checksum}}}\n"
    try:
        release_review.propose({CHOSEN: rule}, "Lab: another Arista version")
        install(image.name, version, switch)
    finally:
        stored.unlink()
        release_review.propose({CHOSEN: before}, "Lab: the versions wanted before")
    print("FIRMWARE PASSED")


def install(image, version, switch):
    ssh = on_switch(switch)
    admin = (STATE / "lab/lab_admin_password").read_text().strip()
    report = "\n".join(jobs.run("NetOps", "firmware_check"))
    expect("the switch is listed as old", switch in report)
    old = re.search(r"flash:/?(\S+)", ssh("admin", admin, "show boot-config") or "")[1]
    with change_window(switch, hours=4):
        try:
            for step in ("copy", "install"):
                answers = {"switches": switch, "step": step}
                text = "\n".join(jobs.run("NetOps", "firmware plan", **answers))
                jobs.run("NetOps write", "firmware", 5400, approval=digest(text), **answers)
                print(f"ok   {step}", flush=True)
            expect("it runs the new version", version in (ssh("admin", admin, "show version") or ""))
            text = "\n".join(jobs.run("NetOps", "firmware plan", switches=switch, step="install"))
            expect("nothing is left to do", '"converged": false' not in text)
        finally:
            ssh(
                "admin",
                admin,
                "configure",
                f"boot system flash:{old}",
                "end",
                "write memory",
                f"delete flash:{image}",
                "reload now",
            )


if __name__ == "__main__":
    main(*sys.argv[1:])
