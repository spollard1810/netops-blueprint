#!/usr/bin/env python3
"""What the platform relies on when it configures an IOS or IOS-XE switch, as cases any target can be checked against.

The unit tests run the cases on the emulator. The same cases over SSH show whether another target (a lab image, a
spare C9300) prints and refuses the same way; every difference is something to fix in the emulator or the configlets:

  docker run --rm -it --network netops-mgmt --entrypoint python3 netops/ios-emulator:1 \\
    /usr/local/lib/contract.py ADDRESS USER GigabitEthernet1/0/20        # asks for the password

Lab targets only. It changes the running configuration of one unused port (it must have no configuration) and VLANs
3901-3915 (they must not exist), removes both again, and never saves. The host key is not checked.
"""

import re
import sys

VLANS = "3901,3903,3905,3907,3909,3911,3913,3915"
PORT, GLOBAL = "port", "global"
# (what it proves, where, lines typed, lines the configuration must then show for that port / those VLANs)
CASES = (
    (
        "VLANs with a default name share a line",
        GLOBAL,
        ["vlan 3901", "name contract-a", f"vlan {VLANS[5:]}"],
        ["vlan 3901", " name contract-a", f"vlan {VLANS[5:]}"],
    ),
    (
        "an access port hides nothing but defaults",
        PORT,
        ["switchport mode access", "switchport access vlan 3901", "description desk 1", "no shutdown"],
        [" description desk 1", " switchport access vlan 3901", " switchport mode access"],
    ),
    (
        "a new value replaces the old one; VLAN 1 is the default",
        PORT,
        ["description desk 2", "switchport access vlan 1", "shutdown"],
        [" description desk 2", " switchport mode access", " shutdown"],
    ),
    (
        "values are removed without repeating them",
        PORT,
        ["no description", "no shutdown", "no switchport mode access"],
        [],
    ),
    (
        "a trunk prints native VLAN, allowed list, mode",
        PORT,
        [
            "switchport trunk allowed vlan 3901,3903",
            "switchport trunk native vlan 3905",
            "switchport mode trunk",
        ],
        [
            " switchport trunk native vlan 3905",
            " switchport trunk allowed vlan 3901,3903",
            " switchport mode trunk",
        ],
    ),
    (
        "two neighbouring VLANs are a list, three are a range",
        PORT,
        ["switchport trunk allowed vlan 10,11,20-22", "no switchport trunk native vlan"],
        [" switchport trunk allowed vlan 10,11,20-22", " switchport mode trunk"],
    ),
    (
        "an empty list is `none`",
        PORT,
        ["switchport trunk allowed vlan none"],
        [" switchport trunk allowed vlan none", " switchport mode trunk"],
    ),
    (
        "every VLAN is the default list",
        PORT,
        ["no switchport trunk allowed vlan", "no switchport mode trunk"],
        [],
    ),
)
# (what it proves, lines typed, text the switch must answer to the last one)
REFUSALS = (
    ("a VLAN name with a space", ["vlan 3901", "name two words"], "% Invalid input detected"),
    ("an unknown command", ["frobnicate"], "% Invalid input detected"),
    ("an unfinished command", ["vlan"], "% Incomplete command"),
)


def configuration(text):
    """The configuration lines of `show running-config` output: no banners of the show command, no comments."""
    skip = re.compile(r"!|Building configuration|Current configuration|end$|\s*$")
    return [line.rstrip() for line in text.splitlines() if not skip.match(line)]


def section(lines, wanted):
    """Blocks whose first line matches `wanted`, first lines included."""
    out, inside = [], False
    for line in lines:
        inside = bool(re.match(wanted, line)) if line[:1] != " " else inside
        out += [line] if inside else []
    return out


def check(send, port):
    """Run every case through `send(line) -> output`; yields (case, None or what was wrong)."""
    send("terminal length 0")
    before = configuration(send("show running-config"))
    head = f"interface {port}"
    if section(before, re.escape(head) + "$") != [head]:
        raise SystemExit(f"{port} must exist and have no configuration")
    if section(before, r"vlan 39(?:0[1-9]|1[0-5])\b"):
        raise SystemExit("VLANs 3901-3915 must not exist")
    if not section(before, "vtp mode (?:transparent|off)$"):
        raise SystemExit("the switch must be in VTP mode transparent or off")

    def configure(lines):
        send("configure terminal")
        answers = [send(line) for line in lines]
        send("end")
        return answers

    try:
        for name, where, typed, expected in CASES:
            answers = configure([head, *typed] if where == PORT else typed)
            shown = configuration(send("show running-config"))
            found = section(shown, r"vlan .*\b39\d\d" if where == GLOBAL else re.escape(head) + "$")
            wanted = [head, *expected] if where == PORT else expected
            refused = [a.strip() for a in answers if a.lstrip(" ^\r\n").startswith("%")]
            yield (
                name,
                None if found == wanted else f"shows {found}, expected {wanted}; answers {refused}",
            )
        for name, typed, expected in REFUSALS:
            answer = configure(typed)[-1]
            yield f"refuses {name}", None if expected in answer else f"answered {answer.strip()!r}"
    finally:
        configure(
            [
                head,
                "no description",
                "no shutdown",
                "no switchport mode",
                "no switchport access vlan",
                "no switchport trunk native vlan",
                "no switchport trunk allowed vlan",
                f"no vlan {VLANS}",
            ]
        )
    after = configuration(send("show running-config"))
    yield (
        "leaves the switch as it was",
        None if after == before else "running-config differs from before",
    )


def main():
    import asyncio
    from getpass import getpass

    import asyncssh

    if len(sys.argv) != 4:
        raise SystemExit("usage: contract.py ADDRESS USER PORT")
    address, user, port = sys.argv[1:]
    password = getpass() if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
    loop = asyncio.new_event_loop()
    connection = loop.run_until_complete(
        asyncssh.connect(address, username=user, password=password, known_hosts=None, client_keys=None)
    )
    process = loop.run_until_complete(connection.create_process(term_type="vt100", term_size=(511, 0)))
    prompt = re.compile(r"(?:^|\n)[\w.-]+(?:\([\w-]+\))?[>#] ?$")

    async def read():
        text = ""
        while not prompt.search(text):
            text += (await asyncio.wait_for(process.stdout.read(65536), 60)).replace("\r", "")
        return text

    def send(line):
        process.stdin.write(line + "\r")
        return loop.run_until_complete(read()).partition("\n")[2].rpartition("\n")[0]

    loop.run_until_complete(read())
    failed = 0
    for name, problem in check(send, port):
        failed += problem is not None
        print(f"{'FAIL' if problem else 'ok  '} {name}" + (f": {problem}" if problem else ""))
    connection.close()
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
