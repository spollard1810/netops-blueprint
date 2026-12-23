"""Site and hardware policy: qualification matrix, profile preview, maintenance impact, bootstrap waves."""

from datetime import UTC, datetime
from pathlib import Path

from netops_inventory.model import Facts, load

from .. import bootstrap, change, maintenance, profiles, qualification, refresh
from ..catalog import definition
from . import emit

NAMES = (
    "hardware-matrix",
    "profile-preview",
    "impact",
    "site-check",
    "bootstrap",
    "refresh",
    "discover",
)


def register(job):
    for name in ("hardware-matrix", "profile-preview"):
        cmd = job(name, target=name == "profile-preview")
        cmd.add_argument("facts", type=Path)
        cmd.add_argument("policy", type=Path)
    cmd = job("impact", target=True)
    cmd.add_argument("policy", type=Path)
    cmd.add_argument("snapshot", type=Path)
    job("site-check").add_argument("policy", type=Path)
    cmd = job("bootstrap", write=True)
    cmd.add_argument("policy", type=Path)
    cmd.add_argument("--site")
    scope = cmd.add_mutually_exclusive_group(required=True)
    scope.add_argument("--facts", type=Path)
    scope.add_argument("--asset", help="one switch of an approved wave; applied by automation/write")
    change.writer_arguments(cmd)
    cmd = job("refresh", target=True)
    # With a site policy: a request from an event source, limited to the policy's members. Without: a person's.
    cmd.add_argument("policy", type=Path, nargs="?")
    cmd.add_argument("--site")
    cmd.add_argument("--reason", choices=["event", "gateway"])
    job("discover")


def run(args, devices, device):
    match args.cmd:
        case "hardware-matrix":
            rows = qualification.matrix(devices, load(args.facts), load(args.policy), args.library)
            emit(rows)
            if any(row["pending"] and row["devices"] for row in rows):
                return 2
        case "profile-preview":
            facts = load(args.facts)[device.name]
            definition(args.library, device, Facts(**facts))
            emit(profiles.preview(device, facts, load(args.policy)))
        case "impact":
            emit(
                maintenance.report(
                    devices, load(args.policy), load(args.snapshot), device.name, datetime.now(UTC)
                )
            )
        case "site-check":
            policy, _ = bootstrap.site(devices, args.policy)
            if policy["site"] != args.policy.stem:
                raise ValueError("site must match filename")
            emit({"site": policy["site"], "members": len(policy["switches"])})
        case "discover":
            emit(refresh.discover(devices))
        case "refresh" if args.policy is None:
            if args.site or args.reason:
                raise ValueError("--site and --reason need a site policy")
            emit(refresh.now(device))
        case "bootstrap" | "refresh":
            policy, scope = bootstrap.site(devices, args.policy)
            if args.site != policy["site"] and (args.site or not getattr(args, "facts", None)):
                raise ValueError("site does not match policy")
            if args.cmd == "refresh":
                if not args.reason:
                    raise ValueError("a site policy needs --reason")
                if policy["mode"] != "live" or device.name not in policy["switches"]:
                    raise ValueError("outside approved collection scope")
                bootstrap.admitted(device, policy["switches"][device.name])
                emit(refresh.enqueue(device, policy["switches"][device.name], args.reason))
            elif args.facts:
                if args.approve:
                    raise ValueError("offline assessment cannot be applied")
                emit(bootstrap.assessment(policy, scope, load(args.facts), args.library))
            else:
                emit(
                    bootstrap.execute(
                        policy,
                        scope,
                        args.library,
                        args.asset,
                        change.observations(args),
                        args.approve,
                        verify=args.verify,
                    )
                )
    return 0
