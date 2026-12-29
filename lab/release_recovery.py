"""Release gate: disaster recovery between two fresh lab/vm.sh guests.

    python -m lab.release_recovery origin   builds a synthetic installation, backs it up, leaves ~/recovery
    python -m lab.release_recovery spare    in another guest, restores and rolls back from ~/recovery alone

The gate owner moves ~/recovery, keeping its file modes, destroys the source guest before starting the spare, and
removes the copies afterwards.
"""

import json
import os
import sys
import tempfile
from pathlib import Path

from lab.recovery_check import _empty_guest, guest_id, phase, read_fixture
from lab.release_evidence import publish

EXCHANGE = Path("/home/netadmin/recovery")


def main():
    if sys.argv[1:] not in (["origin"], ["spare"]):
        raise SystemExit("usage: python -m lab.release_recovery origin|spare")
    name = sys.argv[1]
    _empty_guest()
    if name == "origin":
        if os.path.lexists(EXCHANGE):
            raise SystemExit("A recovery exchange is here already: use a fresh guest")
    elif read_fixture(EXCHANGE)["origin"] == guest_id():
        raise SystemExit("The spare must not be the guest that made the backup")
    with tempfile.TemporaryDirectory(prefix="netops-recovery-", dir="/tmp") as temp:
        result = {"phase": name, "guest": guest_id(), **phase(Path(temp), name, EXCHANGE)}
    publish(result)
    print("RECOVERY PASSED", json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
