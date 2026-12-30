"""python -m tools.setup install | fetch | merged | onboard [--answers FILE] | upkeep | restore FOLDER | rollback
                       address NAME [CERTIFICATE KEY] | okta sheet|check|on|off|status | access | push-login [FILE]
                       template-password NAME | starting-config DEVICE | flows
                       connect-config KIND [VRF]
                       github URL|off|status | sync
                                                          (started by setup.sh)
                       store | admin NAME | token         (started by automation/openbao.sh)

--answers runs the onboarding without screens from a JSON file ("-" for stdin): {"step": {"field": "value"}}.
"""

import getpass
import json
import os
import shlex
import subprocess
import sys

from .services import LOG, ROOT, Stopped, Vault, Waiting
from .upkeep import unfinished

# What a person typed for it, where setup.sh has another word.
TYPED = {
    "install": "sh setup.sh",
    "fetch": "RELEASE_URL=... sh setup.sh upgrade",
    "merged": "sh setup.sh apply",
}
OPENBAO = ("store", "admin", "token")


def again(arguments):
    """The command that goes on where this one stopped."""
    if begun := unfinished():
        return begun["command"]
    verb = arguments[0]
    script = "automation/openbao.sh" if verb in OPENBAO else "setup.sh"
    return TYPED.get(verb) or shlex.join(["sh", script, *arguments])


def _starts_services(arguments):
    return arguments[:1] in (["address"], ["flows"], ["onboard"]) or arguments in (
        ["okta", "on"],
        ["okta", "off"],
    )


def main(arguments):
    if (begun := unfinished()) and arguments[:1] not in (["restore"], ["rollback"]):
        waits = (
            f"This server is in the middle of going back to a backup. Go on with: {begun['command']}"
        )
        if arguments[:1] in (["upkeep"], ["sync"]):  # the timers
            print(waits, flush=True)
            return 0
        raise Stopped(waits)
    if _starts_services(arguments):
        from .install import waits as version_waits

        if version_waits():
            raise Stopped(
                "A newer version waits in this folder for its approval, and this would start it. Finish it first: "
                "sh setup.sh install"
            )
    match arguments:
        case ["install"]:
            from .install import install

            if not install():
                print(
                    "\nThis folder has the merged version now; it goes on with the installation.",
                    flush=True,
                )
                return subprocess.call(["sh", "setup.sh", "install"], cwd=ROOT)
        case ["fetch"]:
            from .install import fetch

            fetch()  # it waits for people, so it only locks out the others where it changes something
        case ["onboard"]:
            from . import services
            from .screens import Onboarding

            services.asks = False  # the screens have the terminal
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
            from .upkeep import alone, choose, restore

            with alone(wait=True):
                begun = unfinished()
                if arguments[0] == "rollback":
                    if begun and not begun["replaces"]:
                        raise Stopped("A restore is not finished")
                    restore(*choose())
                elif (where := os.path.abspath(arguments[1])) == begun.get("where"):
                    restore(where, begun["password"], begun["snapshot"], begun["replaces"])
                else:
                    restore(where)
            # The restored version installs itself; everything it finds done, it leaves.
            try:
                return subprocess.call(["sh", "setup.sh", "install"], cwd=ROOT)
            except KeyboardInterrupt:  # the backup is back: the same command again would begin anew
                return "\nInterrupted. To go on: sh setup.sh"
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
        case ["push-login", *files] if len(files) <= 1:
            from .push_login import main as push_login

            push_login(*files)
        case ["template-password", name]:
            from .push_login import template_password

            template_password(name)
        case ["starting-config", name]:
            from .starting import main as starting

            starting(name)
        case ["connect-config", kind, *vrf] if len(vrf) <= 1:
            from .connect import main as connect

            connect(kind, *vrf)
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


def run(arguments):
    """What the shell gets: an exit code, or the text that says how to go on."""
    try:
        return _run(arguments)
    finally:
        if arguments != ["token"]:  # that one is for whoever asked, who ends it (automation/openbao.sh)
            Vault.end()


def _run(arguments):
    try:
        return main(arguments)
    except Waiting as waiting:
        return f"\nWaiting: {waiting}\nThe command: {again(arguments)}"
    except Stopped as problem:
        details = f"Details: {LOG}. " if LOG.exists() else ""
        return f"\nStopped: {problem}\n{details}Correct it and go on with: {again(arguments)}"
    except (KeyboardInterrupt, EOFError):  # Ctrl+C, or Ctrl+D at a question
        return f"\nInterrupted. To go on: {again(arguments)}"


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
