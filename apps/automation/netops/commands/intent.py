"""Configuration intent and compliance (`intent-*`); the logic lives in netops.intent_jobs."""

from .. import intent_jobs
from . import emit

NAMES = tuple(
    "intent-" + n
    for n in ("filters", "preview", "publish", "audit", "report", "adopt", "change", "fleet")
)
register = intent_jobs.register


def run(args, devices, device):
    result = intent_jobs.run(devices, device, args)
    emit(result)
    if args.cmd in ("intent-report", "intent-audit", "intent-fleet"):
        if any(
            row["status"] not in {"compliant", "exception"} for row in result.get("devices", [result])
        ):
            return 2
    return 0
