"""Lab only, on the platform host: python -m lab.firmware_live IMAGE [SWITCH]

IMAGE: an Arista image in another version than the lab switches have; its name must hold the version (vEOS-lab-4.23.9.swi). The
switch gets it, restarts with it, and goes back to the one it had. The lab's inventory/firmware.yml stays as it is then. About fifteen minutes; the hosts behind it are off meanwhile.
"""

import re
import shutil
import sys
from hashlib import file_digest
from pathlib import Path

from lab.handover_live import digest, expect, jobs, ssh
from tools.setup.services import ROOT, STATE, Stopped, publish


def main(image, switch="lab-sw2"):
    admin = (STATE / "lab/lab_admin_password").read_text().strip()
    image = Path(image)
    version = re.search(r"\d+\.\d+\.\d+\w*", image.name)[0]
    chosen = ROOT / "inventory/firmware.yml"
    stored = STATE / "firmware" / image.name
    shutil.copyfile(image, stored)
    stored.chmod(0o644)
    with stored.open("rb") as file:
        checksum = file_digest(file, "sha512").hexdigest()
    chosen.write_text(f"vEOS: {{version: {version}, file: {image.name}, sha512: {checksum}}}\n")
    try:
        publish({"inventory/firmware.yml": chosen.read_text()}, "Lab: another Arista version", print)
    except Stopped as problem:  # merged; the lab's copy is no Git checkout that could follow
        print("    ", str(problem).splitlines()[0])
    report = "\n".join(jobs.run("NetOps", "firmware_check"))
    expect("the switch is listed as old", switch in report)
    old = re.search(r"flash:/?(\S+)", ssh("admin", admin, "show boot-config") or "")[1]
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
            f"delete flash:{image.name}",
            "reload now",
        )
        stored.unlink()
    print("FIRMWARE PASSED")


if __name__ == "__main__":
    main(*sys.argv[1:])
