"""Who changed a switch, from the syslog it sent.

The receiver (deploy/compose/syslog/syslog-ng.conf) keeps the "my configuration was changed" messages of the last day, each
with the time it arrived and the address that sent it. The configuration itself never says who; a switch that sends no syslog
here has no names. Syslog has no login, so a name is what the switch reported, not proof.
"""

import os
import re
from datetime import datetime
from pathlib import Path

FILES = Path("/srv/syslog")
# IOS, IOS XE, EOS   Configured from console by alice on vty0 (192.0.2.5)
# NX-OS              Configured from vty by alice on 192.0.2.5@pts/0
# EOS session        CONFIG_SESSION_COMMIT_SUCCESS: User alice committed ...
NAMED = re.compile(
    r"Configured from \S+ by (?P<by>\S+)|CONFIG_SESSION_COMMIT_SUCCESS: User '?(?P<user>[^\s']+)"
)
# Without a login name IOS names the line: "by console", "by vty0 (192.0.2.5)".
LINE = re.compile(r"(?:console|con|vty|tty\w?|pts/)\d*", re.I)
NAME = re.compile(r"[\w.@\\-]{1,64}")


def person(message):
    """The login name in one message, or None."""
    found = NAMED.search(message)
    name = found and (found["by"] or found["user"])
    return name if name and NAME.fullmatch(name) and not LINE.fullmatch(name) else None


def who(address, since, until, folder=None):
    """The names that changed the switch at `address` between two reads of it (timestamps), in that order."""
    found = []
    for path in Path(folder or os.getenv("NETOPS_SYSLOG", FILES)).glob("changed.*"):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            continue  # begun anew this moment
        for line in lines:
            time, _, rest = line.partition(" ")
            sender, _, message = rest.partition(" ")
            if sender == address and (name := person(message)):
                at = datetime.fromisoformat(time).timestamp()
                if since < at <= until:
                    found.append((at, name))
    return list(dict.fromkeys(name for _, name in sorted(found)))
