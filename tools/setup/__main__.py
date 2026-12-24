"""python -m tools.setup install | fetch | merged | onboard [--answers FILE] | upkeep | restore FOLDER | rollback
                       address NAME [CERTIFICATE KEY] | okta sheet|check|on|off|status | access | push-login
                       template-password NAME | starting-config DEVICE | flows
                       github URL|off|status | sync
                                                          (started by setup.sh)
                       store | admin NAME | token         (started by automation/openbao.sh)

--answers runs the onboarding without screens from a JSON file ("-" for stdin): {"step": {"field": "value"}}.
"""

import getpass
import json
import os
import subprocess
import sys

from .services import LOG, ROOT, Stopped, Vault


def main(arguments):
    match arguments:
        case ["install"]:
            from .install import install

            install()
        case ["fetch"]:
            from .install import fetch

            fetch()
        case ["onboard"]:
            from .screens import Onboarding

            Onboarding().run()
        case ["onboard", "--answers", source]:
            from .steps import unattended

            text = sys.stdin.read() if source == "-" else open(source, encoding="utf-8").read()
            return unattended(json.loads(text))
        case ["upkeep"]:
            from .upkeep import alone, upkeep

            with alone() as free:
                if free:
                    upkeep()
        case ["restore", _] | ["rollback"]:
            from .upkeep import alone, restore, vacate

            with alone(wait=True):
                if arguments[0] == "rollback":
                    where, password = vacate()
                else:
                    where = arguments[1]
                    password = os.environ.get("BACKUP_PASSWORD") or getpass.getpass("Backup password: ")
                restore(where, password)
            # The restored version installs itself; everything it finds done, it leaves.
            return subprocess.call(["sh", "setup.sh", "install"], cwd=ROOT)
        case ["address", name, *files] if len(files) in (0, 2):
            from .address import set_address
            from .upkeep import alone

            with alone(wait=True):
                set_address(name, *files)
        case ["merged"]:
            from .install import merged
            from .upkeep import alone

            with alone(wait=True):
                merged()
        case ["access"]:
            from .install import access
            from .upkeep import alone

            with alone(wait=True):
                access()
        case ["push-login"]:
            from .push_login import main as push_login

            push_login()
        case ["template-password", name]:
            from .push_login import template_password

            template_password(name)
        case ["starting-config", name]:
            from .starting import main as starting

            starting(name)
        case ["sync"]:
            from .upkeep import alone
            from .yours import main as yours

            with alone() as free:
                if free:
                    yours(arguments)
        case ["github", _]:
            from .upkeep import alone
            from .yours import main as yours

            with alone(wait=True):
                yours(arguments)
        case ["flows"]:
            from .flows import on
            from .upkeep import alone

            with alone(wait=True):
                on()
        case ["okta", verb] if verb in ("sheet", "check", "on", "off", "status"):
            from .okta import COMMANDS
            from .upkeep import alone

            with alone(wait=True):
                COMMANDS[verb]()
        case ["store"]:
            Vault().initialize()
            print("The secrets store is open and unlocks itself after every restart.")
        case ["admin", name]:
            secret = getpass.getpass(f"New password for {name}: ")
            if secret != getpass.getpass("The same again: "):
                raise Stopped("The two passwords differ")
            Vault().add_administrator(name, secret)
            print(f"{name} can sign in at OpenBao's web page (method: Username).")
        case ["token"]:
            print(Vault().token())
        case _:
            raise SystemExit(__doc__)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Stopped as problem:
        sys.exit(f"\nStopped: {problem}\nDetails: {LOG}. Correct it and run sh setup.sh again.")
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. Run sh setup.sh again to continue.")
