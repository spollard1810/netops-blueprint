"""Lab only, on the platform host: python -m lab.connect_live

The lines that let this platform read a switch in use (standards/connect/eos.j2), given to an Arista in a configuration session
that is thrown away: it accepts every line, they only add, and the lines that take them away leave nothing. Changes nothing.
"""

import re

from lab.handover_live import expect, ssh
from tools.setup import connect
from tools.setup.services import STATE

NAME = "netops-connect"


def check(parts, run):
    """`run(*lines)` gives them to the switch and returns what it printed."""
    given = re.sub(r"<secret [^>]+>", "Example12345", parts["add"])
    add, remove = (
        [line for line in text.splitlines() if line not in ("configure", "end")]
        for text in (given, parts["remove"])
    )
    session = f"configure session {NAME}"
    try:
        said = run(session, *add, "show session-config diffs")
        expect("the switch accepts every line", re.findall(r"^% .*", said, re.M), [])
        diffs = [line for line in said.splitlines() if re.match(r"[+-](?![+-])", line)]
        expect("they add", len(diffs) >= len(add), True)
        expect("and replace nothing", [line for line in diffs if line[0] == "-"], [])
        said = run(session, *remove, "show session-config diffs")
        expect("it accepts the way back", re.findall(r"^% .*", said, re.M), [])
        expect("which leaves nothing", re.findall(r"^[+-](?![+-]).*", said, re.M), [])
    finally:
        run(session, "abort")
    said = run(*parts["look"].splitlines(), *parts["check"].splitlines())
    expect(
        "it knows every command to look with",
        re.findall(r"^% (?:Invalid|Incomplete).*", said, re.M),
        [],
    )


def main():
    admin = (STATE / "lab/lab_admin_password").read_text().strip()
    parts = connect.lines("eos", server="172.31.0.1")
    check(parts, lambda *lines: ssh("admin", admin, *lines) or "no answer")
    print("CONNECT PASSED")


if __name__ == "__main__":
    main()
