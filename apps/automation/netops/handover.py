"""Hand a switch over to somebody else: it keeps switching, and nothing of this company stays on it (docs/handover.md).

One change does it all: the new owner's login comes, everything the platform standard lists under `handover` goes. The job
then signs in as the new owner and reads the switch back; until that has worked, the switch undoes everything by itself
(automation/write/_push.yml). What looks like it might still be the company's is listed for a person to look at.

  add     lines for the new owner; {user} is the login name, <secret handover> the password from OpenBao
  remove  regexes for the first line of blocks that go, in this order: who may do what before the servers that are asked
  inside  {regex for a first line: regex for the lines in it that go}
"""

import re

from . import Refused, intent, sections
from .change import MOVING

SECRET = "handover"
# What a person should look at afterwards: addresses, links and passwords outside of ports and routes.
SUSPECT = re.compile(
    r"\d+\.\d+\.\d+\.\d+|://|\b(?:key|password|secret|crypto|certificate|trustpoint|contact)\b", re.I
)
OWN = re.compile(r"^(?:interface|router|ip route|ip routing|ip default-gateway|vlan) ")
# `no` wants only the beginning of these lines; the rest is a password or repeats itself.
SHORT = (
    r"username \S+",
    r"enable (?:secret|password)",
    r"banner \S+",
    r"snmp-server user \S+ \S+ v\S+",
    r"snmp-server community \S+",
    r"ntp authentication-key \d+",
    r"(?:ntp server|tacacs-server host|radius-server host) .*?\d+\.\d+\.\d+\.\d+",
    r"(?:tacacs|radius)-server key",
    r"daemon \S+",
)


def _no(line):
    return "no " + next((found[0] for rule in SHORT if (found := re.match(rf"{rule}\b", line))), line)


def plan(platform, standard, running, user):
    """The same as sections.plan. `confirm`: lines IOS asks about before it does them."""
    rules = standard.get("handover")
    if not rules:
        raise ValueError(f"the {platform} standard does not say what a handover removes (`handover`)")
    sections.refuse_without_undo(platform, running)
    # What the switch writes by itself is another value every time, so the plan could never be approved. It is nobody's either.
    blocks = [block for block in sections.blocks(running) if not block[0].startswith(MOVING)]
    wanted = [
        line.format(user=user).replace("<secret>", sections.secret(SECRET)) for line in rules["add"]
    ]
    there, going = set(), {}
    for block in blocks:
        same = next((want for want in wanted if sections.same_line(want, block[0])), None)
        if same:
            there.add(same)
        elif block[0].startswith(f"username {user} "):
            raise ValueError(
                f"the switch has a user {user} already, with other rights: choose another name"
            )
        elif rule := next((r for r in rules["remove"] if re.match(r, block[0])), None):
            going.setdefault(rule, []).append(block)
    removed = [block for rule in rules["remove"] for block in going.get(rule, [])]
    ends = [_no(block[0]) for block in removed]
    # `aaa ... default group tacacs+` goes before `aaa ... default local` comes: both are the list `default`.
    first = [line for line in ends if line.startswith("no aaa ")]
    rest = [line for line in ends if line not in first]
    confirm = [line for line in rest if platform == "ios" and line.startswith("no username ")]
    changes = [{"parents": [], "lines": [*first, *(w for w in wanted if w not in there)]}]
    kept = [block for block in blocks if block not in removed]
    for block in kept:
        inside = next(
            (r for head, r in rules.get("inside", {}).items() if re.match(head, block[0])), None
        )
        if inside and (lines := [f"no {line.strip()}" for line in block[1:] if re.match(inside, line)]):
            changes.append({"parents": [block[0]], "lines": lines})
            removed.append([block[0], *(line for line in block[1:] if re.match(inside, line))])
    changes.append({"parents": [], "lines": [line for line in rest if line not in confirm]})
    changes = [change for change in changes if change["lines"]]
    gone = {line for block in removed for line in block[1:]}
    shown = sections.render([*changes, *([{"parents": [], "lines": confirm}] if confirm else [])])
    return {
        "blocks": ["handover"],
        "running": "".join(line + "\n" for block in removed for line in block),
        "intended": "".join(line + "\n" for line in wanted),
        "changes": changes,
        "confirm": confirm,
        "send": sections.masked(shown),
        "rollback": [],
        # `no tacacs server X` takes more lines along than it names.
        "goes": sections.masked(
            "".join(line + "\n" for block in removed for line in block)
        ).splitlines(),
        "left": [
            sections.masked(line.strip())
            for block in kept
            if not OWN.match(block[0])
            and not any(sections.same_line(want, block[0]) for want in wanted)
            for line in block
            if SUSPECT.search(line) and line not in gone
        ],
        "login": {"user": user, "secret": SECRET},
    }


def push(device, raw, user, approval=None, *, verify=False):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{2,30}", user):
        raise Refused("the new owner's login name: 3 to 31 small letters, digits, - and _")

    def work(facts, config):
        return plan(device.platform, intent.standard(device.platform), config, user)

    return intent.gate(device, raw, approval, work, verify=verify)
