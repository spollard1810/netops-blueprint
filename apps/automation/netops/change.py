"""Shared review gate for device writes (netops.intent, provision identity, bootstrap). The device is only ever touched
by automation/write/*.yml.

Every writer command runs twice per job, both read-only on the device:
`--emit-vars` names the one eligible target, then `--emit-vars --observed FILE` validates the state the
playbook captured and prints the exact intent as Ansible vars. Nothing here opens a device session.

Once a job has sent something, `meanwhile` tells its lines from what somebody else typed on the switch since then. A job takes
back only its own, and does not save what nobody reviewed (automation/write/_undo.yml, _persist.yml).
"""

import json
import re
import sys
from hashlib import sha256
from pathlib import Path

from netops_inventory.model import PLATFORMS, SWITCH_ROLES

from . import Refused, collectors, sections
from .sections import CLOUDVISION, cloudvision

# ansible_network_os per platform (netops_inventory.model.PLATFORMS); collections pinned in automation/collections.yml.
NETWORK_OS = {name: p.network_os for name, p in PLATFORMS.items() if p.network_os}
PORTS = {
    "ios": r"GigabitEthernet\d+/\d+/\d+",
    "nxos": r"Ethernet\d+/\d+",
    "eos": r"Ethernet\d+(?:/\d+)?",
    "aoscx": r"\d+/\d+/\d+",
}
# Lines nobody typed: how long the output is, and the clock correction an older Catalyst writes by itself.
MOVING = ("Building configuration", "Current configuration", "ntp clock-period")
MODE, ACCESS = "switchport mode ", "switchport access vlan "
VLANS = re.compile(r"(?:no )?switchport (?:mode|access vlan|trunk (?:allowed|native) vlan)\b")
MOVED = "the same lines in another order"
EVERY = frozenset(range(1, 4095))  # the VLANs of a trunk without a list
TRUNK = re.compile(r"(?:no )?switchport trunk allowed vlan(?: (add|remove))?(?: ([\d,-]+|none))?")
# A line that needs a VLAN: a port in it, a trunk that carries it, its interface.
USES = re.compile(r"\bvlan (?:add )?([\d,-]+)$|^interface Vlan(\d+)$")
# Where a password can follow. What comes after the first such word is not shown, whatever it is.
HIDE = re.compile(
    r"(\b(?:key|key-string|password|secret|community|psk|md5|sha\d*|aes\d*|des|snmp-server host \S+"
    r"|(?:standby|vrrp) \d+ authentication) ).+|(?<=://)[^/@\s]+(?=@)",
    re.I,
)


def writer_arguments(command):
    command.add_argument(
        "--emit-vars", action="store_true", help="print Ansible vars for automation/write"
    )
    command.add_argument("--observed", metavar="FILE", help="JSON device observations; - reads stdin")
    command.add_argument(
        "--verify", action="store_true", help="require the observed state to be converged"
    )


def observations(args):
    """Return the playbook's captured device state, or None for the target-only first pass."""
    if not args.emit_vars:
        raise ValueError("device writes run through automation/write; add --emit-vars")
    if not args.observed:
        if args.verify:
            raise ValueError("verification needs the observed device state")
        return None
    raw = (
        json.load(sys.stdin)
        if args.observed == "-"
        else json.loads(Path(args.observed).read_text("utf-8"))
    )
    if not isinstance(raw, dict) or not all(isinstance(v, dict) for v in raw.values()):
        raise ValueError("expected device name to observation mapping")
    return raw


def target(device, *, config=True):
    """The only management endpoint a playbook may log in to, and the read-only commands to capture."""
    if device.platform not in NETWORK_OS or device.role not in SWITCH_ROLES:
        raise ValueError("endpoint is not eligible for switch access")
    show = {
        "info": "show system" if device.platform in ("aos", "aoscx") else "show version",
        "hardware": {"aos": "show modules", "nxos": "show inventory"}.get(device.platform),
        "config": "show running-config" if config else None,
    }
    return {
        "name": device.name,
        "address": device.address,
        "platform": device.platform,
        "network_os": NETWORK_OS[device.platform],
        "observe": show,
    }


def observed(device, raw, *, config=True):
    """Parse one captured observation like a live read: facts plus the full running config. No setting lets a writer
    touch a switch CloudVision manages."""
    if (
        not isinstance(raw, dict)
        or raw.keys() - {"info", "hardware", "config", "planned"}
        or not isinstance(raw.get("info"), str)
    ):
        raise ValueError("incomplete device observation")
    facts = collectors.switch_facts(device.platform, raw["info"], raw.get("hardware") or "")
    if not config:
        return facts, None
    text = whole(raw.get("config"), device.platform)
    if cloudvision(device.platform, text):
        raise Refused(CLOUDVISION)
    return facts, text.encode()


def whole(config, platform):
    """A captured running configuration, or an error when it is not all of one. Half of one looks like a switch without the other
    half: a trunk without its `switchport mode trunk`, or lines somebody has removed."""
    if not isinstance(config, str) or not sections.answered(config):
        raise Refused("running configuration missing, paged or rejected")
    if platform in ("ios", "eos") and config.split()[-1:] != ["end"]:
        raise Refused(
            "the switch's answer broke off: its running configuration does not finish with `end`. Start the job again"
        )
    return config


def digest(document):
    return sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def authorize(document, approval):
    if approval != digest(document):
        raise ValueError("reviewed plan hash required")


def minutes(commands):
    """How long the switch waits for the job before it puts everything back by itself: five minutes, and one more for every
    twenty lines after the first twenty. Every block of a push takes a moment, and reading a stack back takes up to a minute."""
    return 5 + max(0, len(commands) - 1) // 20


def meanwhile(platform, before, now, write):
    """What is different on the switch since the job read it (`before`), told apart by the lines the job sent (`write`, as the
    gate gave it):

    `write`: as the gate gave it, with `apart`, the beginning of first lines that are compared elsewhere (netops.firmware), and
    when the job failed `reached`, how many of its changes were sent, and `took`, how many of
    them the switch took for sure. `back`: what an earlier look called `ours` and the job has taken back since; that these are gone
    is nobody else's doing.

    others  what is not from this job, in words: somebody typed it. It stays, because the switch wins
    ours    this job's lines that are there
    undo    the commands that take back exactly those; None when only the switch itself can do it (a handover)
    stuck   those of `ours` that no command takes back: the line before cannot be typed as the switch prints it
    by_hand what a person has to type again for them
    needed  this job's VLANs that stay all the same, because somebody else's lines use them, and its VLAN lines of a port on which
            somebody else typed one: half of each would be a port nobody wanted

    What a switch adds or drops by itself because of one of the job's lines counts as somebody else's. That is the safe side:
    it stays, and a person looks at it before anything is saved."""
    write = write | {"changes": write["changes"][: write.get("reached")]}
    apart = tuple(write.get("apart", ()))
    sent, old, new = _sent(write), _places(before, apart), _places(whole(now, platform), apart)
    took = _sent({"changes": write["changes"][: write.get("took", 0)]})
    back = set(write.get("back", []))
    took = {
        place: [one for one in lines if _words(place, one) not in back] for place, lines in took.items()
    }
    restored = [line.strip() for line in write.get("restore", [])]
    rows, stays = {}, []
    for place, lines in new.items():
        if place in old or place in sent[""]:
            rows[place] = _compared(old.get(place, []), lines, sent.get(place, []), restored)
            if place.startswith("interface ") and not restored:
                rows[place], more = _whole_port(
                    rows[place], lines, sent.get(place, []), took.get(place, [])
                )
                stays += [(place, line) for line in more]
    others = [(place, *one) for place, part in rows.items() for *_, typed in part for one in typed]
    others += [
        (place or "first level", MOVED, "") for place in rows if _moved(old.get(place, []), new[place])
    ]
    # A block somebody made, with the lines in it.
    others += [
        (head, line.strip(), "") for place, head, _ in others if not place for line in new.get(head, [])
    ]
    made = {line for line, back, _ in rows[""] if line and line != back}
    used = {
        vid
        for line in [*(line for _, line, _ in others), *(line for _, line in stays)]
        if not line.startswith("no ") and (found := USES.search(line))
        for vid in sections.vlan_ids(found[1] or found[2])
    }
    needed = {
        head
        for head in made
        if any(typed for *_, typed in rows.get(head, []))
        or ((vlan := re.fullmatch(r"vlan (\d+)", head)) and int(vlan[1]) in used)
    }
    ours, stuck, by_hand, running, target = [], [], [], [], []
    for place, part in rows.items():
        if place in made:  # comes or goes with its first line
            continue
        mine = [(line, back) for line, back, _ in part if line != back and line not in needed]
        ours += [_words(place, line or f"no {back}") for line, back in mine]
        layers = place and sections._nested(new[place], old.get(place, []))
        for line, back in list(mine):
            if layers or not all(map(_typed, [back, *(() if place else old.get(back, []))])):
                mine.remove((line, back))
                stuck.append(_words(place, line or f"no {back}"))
                by_hand.append(_words(place, back or f"no {line}"))
        if not place:
            running += [text for line, _ in mine if line for text in (line, *new[line])]
            target += [text for _, back in mine if back for text in (back, *old[back])]
        elif mine:
            after = {line: back for line, back in mine if line}
            lines = [line.strip() for line in new[place]]
            wanted = [after.get(line, line) for line in lines]
            wanted += [back for line, back in mine if not line]
            running += [place, *(f" {line}" for line in lines)]
            target += [place, *(f" {line}" for line in wanted if line)]
    if not ours:
        undo = []
    elif write.get("restore"):  # a port that is off for a moment: its own lines bring it back
        undo = [*write["changes"][0]["parents"], *write["restore"]]
    elif write.get("login") or platform not in sections.HIER_OS:
        undo = None
    else:
        undo = _commands(platform, running, target)
    return {
        "others": [_words(*one) for one in others],
        "ours": ours,
        "undo": undo,
        "stuck": stuck,
        "by_hand": by_hand,
        "needed": sorted(needed) + [_words(*one) for one in stays],
    }


def _typed(line):
    """Whether a job can type this line: no umlaut, no `?`, not too long."""
    from .intent import SAFE_LINE

    return not line or bool(SAFE_LINE.fullmatch(line.strip()))


def _whole_port(rows, now, sent, took):
    """(`rows`, this job's lines that stay). With another mode the VLAN lines of a port are one value. Once somebody else typed one
    of them, or took one of this job's away, all of them stay as they are now. `took`: the lines the switch took for sure."""
    about = [one for one in sent if VLANS.match(one)]
    if not any(one.removeprefix("no ").startswith((MODE, ACCESS)) for one in about):
        if not any(
            VLANS.match(one) and one.removeprefix("no ").startswith(MODE)
            for row in rows
            for one in row[:2]
            if one
        ):
            return rows, []
    there = {line.strip() for line in now}
    last = {sections._subject(one.removeprefix("no ")): one for one in took if VLANS.match(one)}
    # What a switch prints whenever it has it. A mode `access` or VLAN 1 is not.
    gone = [
        one
        for one in last.values()
        if re.fullmatch(r"switchport (?:mode trunk|(?:access|trunk native) vlan (?!1$)\d+)", one)
        and one not in there
    ]
    vlans = [row for row in rows if VLANS.match(row[0] or row[1] or row[2][0][0])]
    if not gone and not any(typed for *_, typed in vlans):
        return rows, []
    out, stays, named = [], [], False
    for row in rows:
        line, back, typed = row
        if row in vlans:
            stays += [line] if line and line != back and not typed else []
            row = line, line, typed
            named = named or bool(typed)
        out.append(row)
    if not named:
        out.append(("", "", [(f"no {one}", "") for one in gone]))
    return out, stays


def _commands(platform, running, target):
    """What makes `target` of `running`; None when a line of it cannot be typed."""
    have, want = ("".join(line + "\n" for line in side) for side in (running, target))
    changes = sections._short_lists(sections.remediation(platform, have, want), have)
    lines = []
    for item in changes:  # `exit`: the next line may be one of the first level
        lines += item["parents"] + item["lines"] + (["exit"] if item["parents"] else [])
    return lines if all(map(_typed, lines)) else None


def _places(config, apart=()):
    """{"": first lines, a first line: the lines below it}, without comments and what changes by itself."""
    found = {"": []}
    for head, *lines in sections.blocks(config):
        if not head.startswith((*MOVING, *apart)):
            found[""].append(head)
            found.setdefault(head, []).extend(
                one for line in lines if line.strip() not in ("", "!") for one in _single(line)
            )
    return found


def _single(line):
    """Aruba CX shows `mac-notify traps learned` and `mac-notify traps removed` as one line."""
    start, words, kinds = line.partition("mac-notify traps ")
    return [f"{start}{words}{kind}" for kind in kinds.split()] if kinds else [line]


def _sent(write):
    """The job's lines, by the same places. The first line of a block counts as sent too: it makes the block."""
    found = {"": [item["command"] for item in write.get("confirm", [])]}
    for change in write["changes"]:
        found[""] += change["parents"][:1]
        found.setdefault("".join(change["parents"][:1]), []).extend(map(str.strip, change["lines"]))
    return found


def _compared(before, now, sent, restored):
    """[(line now, that line without this job, [(line somebody else typed, what it replaced)])] for each difference in one
    place; "" stands for no line."""
    out = []
    for was, line, _ in sections._slots(before, now, []):
        was, line = (was or "").strip(), (line or "").strip()
        if was == line:
            continue
        lists = [sections._vids(one) if one else EVERY for one in (was, line)]
        if (was or line).startswith(sections.ALLOWED) and None not in lists:
            out.append(_trunk(was, line, *lists, sent))
        elif _from_here(was, line, sent, restored):
            out.append((line, was, []))
        else:
            out.append((line, line, [(line, was) if line else (f"no {was}", "")]))
    return out


def _moved(before, now):
    """Whether lines that are still there have changed places, which matters in an access list."""
    was, line = ([*dict.fromkeys(map(str.strip, side))] for side in (before, now))
    both = {*was} & {*line}
    return [one for one in was if one in both] != [one for one in line if one in both]


def _from_here(was, line, sent, restored):
    """Whether this job's lines made `line` of `was`."""
    if line:
        return any(sections.same_line(one, line) for one in sent)
    removed = [one.removeprefix("no ") for one in sent if one.startswith("no ")]
    return (
        any(sections.same_line(one, was) or was.startswith(one + " ") for one in removed)
        or was in restored
        # EOS does not print `switchport mode access`: the other mode is gone, and nothing is in its place.
        or (was.startswith(MODE) and any(one.startswith(MODE) for one in sent))
    )


def _trunk(was, line, before, now, sent):
    """`_compared` for the VLANs of a trunk, which are many values in one line: this job's go back, somebody else's stay."""
    steps = [before]  # the list after each line of this job
    for one in sent:
        if found := TRUNK.fullmatch(one):
            vids = set(sections.vlan_ids(found[2])) if found[2] else EVERY
            last = steps[-1]
            steps.append({"add": last | vids, "remove": last - vids}.get(found[1], vids))
    mine = len(steps) > 1
    if mine and line and not was:  # there is a list now, so the switch has taken the first line
        steps = steps[1:]
    added, gone = now - set().union(*steps), steps[0].intersection(*steps) - now
    if (
        gone and line and not was and mine
    ):  # somebody made the new list shorter: that is the one they want
        return line, line, [(line, "")]
    if (added or gone) and (not line or not (mine or was)):
        typed = [(line or f"no {sections.ALLOWED.strip()}", was)]
    else:
        parts = ("add", added), ("remove", gone)
        typed = [(f"{sections.ALLOWED}{verb} {sections.vlan_list(v)}", "") for verb, v in parts if v]
    back = (before | added) - gone
    if back in (before, now):
        return line, was if back == before else line, typed
    return line, sections.ALLOWED + sections.vlan_list(back), typed


def _words(place, line, was=""):
    """A line for people to read. What can be a password stays hidden, with everything after it."""

    def shown(text):
        if sections.FREE_TEXT.match(text):
            return text
        return HIDE.sub(lambda found: f"{found[1] or ''}{sections.HIDDEN}", text)

    text = (f"{place}: " if place else "") + shown(line) + (f" (before: {shown(was)})" if was else "")
    return text.replace('"', "'")  # NetBox reads a reason up to the next "
