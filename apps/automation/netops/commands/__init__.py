"""`netops` subcommands, one module per domain. Each module defines:

    NAMES             subcommands it owns
    register(job)     adds them to the parser (`job(name, target=, write=, sample=)` from netops.cli)
    run(args, devices, device) -> exit code (0 ok, 2 findings; exceptions mean failure)

netops.cli imports a module only when one of its commands runs. Add a command: put it in the matching
module (or a new one listed in netops.cli.MODULES), then add its job to automation/catalog.yml.
"""

import json

from .. import change


def emit(value):
    print(json.dumps(value, indent=2, sort_keys=True), flush=True)


def reviewed(args, document):
    """Plan without --approve (print plan + digest); with it, require the digest and return True."""
    if not args.approve:
        emit({"plan": document, "sha256": change.digest(document)})
        return False
    change.authorize(document, args.approve)
    return True
