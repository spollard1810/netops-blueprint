"""python -m tools.setup install | onboard [--answers FILE]   (started by setup.sh)

--answers runs the onboarding without screens from a JSON file ("-" for stdin): {"step": {"field": "value"}}.
"""

import getpass
import json
import os
import sys

from .services import LOG, Stopped, Vault


def sign_in():
    """The first login exists until the unlock keys are handed over; from then on a person signs in."""
    if Vault().administrator():
        return
    if Vault().status().get("sealed"):
        raise Stopped(
            "The secrets store is locked. Unlock it with 3 keys: sh automation/openbao.sh unseal"
        )
    name = input("OpenBao administrator: ").strip()
    os.environ["BAO_TOKEN"] = Vault.sign_in(name, getpass.getpass("Password: "))


def main(arguments):
    match arguments:
        case ["install"]:
            from .install import install

            install()
        case ["onboard"]:
            from .screens import Onboarding

            sign_in()
            Onboarding().run()
        case ["onboard", "--answers", source]:
            from .steps import unattended

            text = sys.stdin.read() if source == "-" else open(source, encoding="utf-8").read()
            return unattended(json.loads(text))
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
