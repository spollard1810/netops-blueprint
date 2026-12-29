"""One switch or site at a time: read it now, and the MAC notification rollout with its site policy."""

from pathlib import Path

from netops_inventory.model import load

from .. import bootstrap, change, refresh
from . import emit

NAMES = ("site-check", "bootstrap", "refresh", "discover")


def register(job):
    job("site-check").add_argument("policy", type=Path)
    cmd = job("bootstrap", write=True)
    cmd.add_argument("policy", type=Path)
    cmd.add_argument("--site")
    scope = cmd.add_mutually_exclusive_group(required=True)
    scope.add_argument("--facts", type=Path)
    scope.add_argument("--asset", help="one switch of an approved wave; applied by automation/write")
    cmd.add_argument("--ticket", help="the change ticket; it must be the policy's")
    change.writer_arguments(cmd)
    job("refresh", target=True)
    job("discover")


def run(args, devices, device):
    match args.cmd:
        case "site-check":
            policy, _ = bootstrap.site(devices, args.policy)
            if policy["site"] != args.policy.stem:
                raise ValueError("site must match filename")
            emit({"site": policy["site"], "members": len(policy["switches"])})
        case "discover":
            emit(refresh.discover(devices))
        case "refresh":
            emit(refresh.now(device))
        case "bootstrap":
            policy, scope = bootstrap.site(devices, args.policy)
            if args.site != policy["site"] and (args.site or not args.facts):
                raise ValueError("site does not match policy")
            if args.facts:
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
                        ticket=args.ticket,
                    )
                )
    return 0
