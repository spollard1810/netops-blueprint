"""Run the portable, isolated rehearsal without any production endpoints."""

import json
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
