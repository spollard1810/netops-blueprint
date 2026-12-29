#!/usr/bin/env python3
"""What the platform relies on when it configures an IOS or IOS-XE switch, as cases any target can be checked against.

The unit tests run the cases on the emulator. The same cases over SSH show whether another target (a lab image, a
spare C9300) prints and refuses the same way; every difference is something to fix in the emulator or the configlets:

  docker run --rm -it --network netops-mgmt --entrypoint python3 netops/ios-emulator:1 \\
    /usr/local/lib/contract.py ADDRESS USER GigabitEthernet1/0/20        # asks for the password

Lab targets only. It changes the running configuration of one unused port (it must have no configuration), VLANs 3901-3915
(they must not exist) and two name servers, removes them again, and never saves. It starts the switch's countdown twice, stops it once and
has it put the configuration back once: nobody else may work on the switch meanwhile, and it needs an archive path (`archive`,
`path flash:...`). The host key is not checked.

Two things are not checked here, because a switch does them by itself and not on command. The emulator has them from Cisco's
documentation: `ntp clock-period`, which an older Catalyst keeps changing in its running configuration, and a certificate, which
the startup configuration only names (`nvram:IOS-Self-Sig#1.cer`). Neither counts as an unsaved change (automation/write/_persist.yml).
"""

import re
import sys

VLANS = "3901,3903,3905,3907,3909,3911,3913,3915"
SERVERS = ("192.0.2.241", "192.0.2.242")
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


TIMER, NONE = "show archive config rollback timer", "no rollback confirmed change"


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


def countdown(send, head):
    """The countdown that undoes a push nobody confirms (automation/write/_send.yml): yields like `check`."""

    def counts():
        return NONE not in send(TIMER).lower()

    def start(description):
        send("configure terminal revert timer 5")
        for line in (head, f"description {description}", "end"):
            send(line)

    def problem():
        """After either end of it: none counts down, and the port has what was kept."""
        shown = section(configuration(send("show running-config")), re.escape(head) + "$")
        kept = [head, " description contract kept"]
        return "it still counts down" if counts() else None if shown == kept else f"shows {shown}"

    if counts():
        yield "says when nothing counts down", "it counts down for somebody"
        return
    yield "says when nothing counts down", None
    start("contract kept")
    began = counts()
    yield "a change can start a countdown", None if began else "it does not; is there an archive path?"
    if not began:
        return
    send("configure confirm")
    yield "`configure confirm` stops it and keeps the change", problem()
    start("contract undone")
    send("configure revert now")
    yield "`configure revert now` puts back what was there when it started", problem()


def servers(send):
    """A name server is added to the others and removed alone, whether the switch prints one line for all (IOS XE) or one for each
    (IOS 15): what the push of block `dns` counts on (netops.sections)."""

    def shown():
        lines = configuration(send("show running-config"))
        return [
            word for line in lines if line.startswith("ip name-server ") for word in line.split()[2:]
        ]

    before = shown()
    for what, no, wanted in (("adds", "", [*before, *SERVERS]), ("removes", "no ", before)):
        for line in (
            "configure terminal",
            *(f"{no}ip name-server {server}" for server in SERVERS),
            "end",
        ):
            send(line)
        found = shown()
        yield f"{what} a name server alone", None if found == wanted else f"has {found}, not {wanted}"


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
        yield from servers(send)
        yield from countdown(send, head)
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
                *(f"no ip name-server {server}" for server in SERVERS),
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
