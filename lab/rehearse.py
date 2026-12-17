"""Run the portable, isolated rehearsal without any production endpoints."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

from lab.operations import rehearse
from lab.recovery import drill
from netops_inventory.model import load
from tools.migration.ownership import assess


def main():
    directory = Path("examples/awx")
    report = assess(
        load(Path("automation/catalog.yml")),
        *(load(directory / name) for name in ("templates.json", "operations.yml", "routes.yml")),
    )
    if report["blocked"]:
        raise RuntimeError("conflicting synthetic routes")
    print(json.dumps(report), flush=True)
    if shutil.which("ansible-playbook"):
        subprocess.run([sys.executable, "-m", "lab.awx_links"], check=True)
    else:
        # Windows: run Ansible inside a Linux container. No Docker socket or host credentials.
        image = "netops-awx-rehearsal:2.20.12"
        subprocess.run(
            ["docker", "build", "-t", image, "-"],
            input=Path("lab/awx.Dockerfile").read_bytes(),
            check=True,
        )
        subprocess.run(
            ["docker", "run", "--rm", "--network=none", "-v", f"{Path.cwd()}:/project:ro", image],
            check=True,
        )
    subprocess.run([sys.executable, "-m", "lab.identity", "test"], check=True)
    result = rehearse()
    print(
        json.dumps(
            {
                "mock_events": len(result["history"]),
                "health": result["impact"]["health"],
                "pending_hardware_cohorts": sum(bool(row["pending"]) for row in result["hardware"]),
            }
        ),
        flush=True,
    )
    print(json.dumps(drill()))


if __name__ == "__main__":
    main()
