"""Configuration sections: which lines a standard block owns, and the exact lines that make a switch match NetBox.

One implementation for three readers, so they always agree:
  * netops.observed   standard/<device>.cfg in the observed-state repository (what netbox-config-diff compares)
  * netops.intent     the push job: plan, apply and read-back (automation/write/intent.yml)
  * NetBox            the branch preview script (deploy/compose/netbox: the image copies this file into the
                      netops_netbox plugin), so a preview shows the same lines a push would send

A platform standard (standards/platforms/<platform>.yml) names its blocks; per block:
  owns      regex for the first line of every running-config block it owns
  children  optional regex: only child lines matching it are owned (the rest of the block is left alone)
  template  optional regex: the child lines of port templates (standards/ports/), owned only on the ports that have one
`push` lists the blocks NetBox pushes: its ports and VLANs. `offer` lists the blocks somebody may push by choosing them
in the form: NTP, SNMP and so on. Every other block is compared but never sent.

A template writes a password as `{{ 'tacacs' | secret }}`. That becomes `<secret tacacs>` here, and the job puts the value
from OpenBao in its place in the moment it sends the line (automation/write/_send.yml). A switch shows its passwords only
scrambled, so two lines that differ only there count as the same.

Needs only the standard library and hier_config 2.3.1 (the version netbox-config-diff installs in NetBox).
"""

import copy
import re

# hier_config's name for each netops platform that has a standard.
HIER_OS = {"eos": "eos", "ios": "ios"}

# A new value replaces the old one on these platforms; without these rules hier_config would first negate the old
# line (`no switchport trunk allowed vlan 10,20` briefly allows every VLAN on the trunk).
ONE_VALUE = (
    "description ",
    "switchport mode ",
    "switchport access vlan ",
    "switchport trunk allowed vlan ",
    "switchport trunk native vlan ",
)
IDEMPOTENT = [
    {"lineage": [{"startswith": "interface"}, {"startswith": prefix}]} for prefix in ONE_VALUE
] + [
    {"lineage": [{"startswith": "vlan "}, {"startswith": "name "}]},
    # `no snmp-server contact OLD` would remove the new contact as well.
    {"lineage": [{"startswith": "snmp-server contact "}]},
    {"lineage": [{"startswith": "snmp-server location "}]},
    {"lineage": [{"startswith": "snmp-server chassis-id "}]},
]
# Remove a description without repeating its old text.
NEGATE_WITH = [
    {"lineage": [{"startswith": "interface"}, {"startswith": "description "}], "use": "no description"}
]


SECRET = re.compile(r"<secret ([a-z][a-z0-9_-]*)>")
HIDDEN = "<secret hidden>"  # what the copies without passwords have in their place


def secret(name):
    """The place of a password in a template; `secret` in the standard's configlets."""
    if not SECRET.fullmatch(f"<secret {name}>") or name == "hidden":
        raise ValueError(f"name a password with small letters, digits, - and _, not {name!r}")
    return f"<secret {name}>"


def hide_secrets(line):
    """The line without the password's name, as in the copies without passwords; used by standards/root.j2."""
    return SECRET.sub(HIDDEN, line)


def secret_names(changes):
    """The passwords these changes need."""
    return sorted({name for c in changes for line in c["lines"] for name in SECRET.findall(line)})


def _same_secrets(running, intended, again=False):
    """`running` with each line that differs from an intended one only in the password replaced by that one. `again`: without
    those lines, so that they are sent once more."""
    out = {}
    for name, lines in running.items():
        wanted = heads(intended.get(name, []))
        out[name] = []
        for block in heads(lines):
            # A line of the same block, or a first line of any.
            inside = next((w[1:] for w in wanted if w[0].split() == block[0].split()), [])
            for number, line in enumerate(block):
                same = next(
                    (
                        want
                        for want in (inside if number else [w[0] for w in wanted])
                        if SECRET.search(want) and _secret_pattern(want).fullmatch(line.strip())
                    ),
                    None,
                )
                if same is None:
                    out[name].append(line)
                elif not again:
                    out[name].append(same)
    return out


def _secret_pattern(line):
    around = [re.escape(part) for part in SECRET.split(line.strip())[::2]]
    return re.compile(r"(?:(?:\d|sha512) )?(?:<secret hidden>|\S+)".join(around))


def same_line(want, line):
    """True when `line` is `want`, whatever password it has in the place of its <secret NAME>."""
    return bool(_secret_pattern(want).fullmatch(line.strip()))


def _split(text):
    """The configuration in order, nothing left out: [first line, indented children...] per top-level block, and [line] for
    each comment (`!`), empty line and `end`. A banner keeps its body up to its terminator (EOF, or the delimiter)."""
    lines, out, last, index = text.splitlines(), [], None, 0
    while index < len(lines):
        line = lines[index].rstrip()
        index += 1
        if _comment(line):
            out.append([line])
            continue
        if line[0].isspace() and last:
            last.append(line)
            continue
        last = [line]
        out.append(last)
        end = _banner_end(line) if line.startswith("banner ") else None
        while end is not None and index < len(lines):
            body = lines[index].rstrip()
            index += 1
            last.append(body)
            if (body.strip() == "EOF") if end == "EOF" else (end in body):
                break
    return out


def _comment(line):
    return not line.strip() or line.startswith("!") or line == "end"


def blocks(text):
    """Top-level blocks of an IOS-style configuration, without comments. Lines the switch groups or splits only for
    printing are put into one form (`_one_form`)."""
    return [form for block in _split(text) if not _comment(block[0]) for form in _one_form(block)]


def _one_form(block):
    """`vlan 20,30` (VLANs with default names share a line) becomes one block per VLAN, and an IOS trunk list
    continued on `switchport trunk allowed vlan add ...` lines becomes one line."""
    group = re.fullmatch(r"vlan (\d[\d,-]*[,-]\d+)", block[0])
    if group:
        return [[f"vlan {vid}", *block[1:]] for vid in vlan_ids(group[1])]
    out = []
    for line in block:
        more = re.fullmatch(r"\s+switchport trunk allowed vlan add (\S+)", line)
        if more and re.match(r"\s+switchport trunk allowed vlan \d", out[-1]):
            out[-1] += "," + more[1]
        else:
            out.append(line)
    return [out]


def _banner_end(line):
    """What ends a banner that starts on `line`: EOF (EOS), its delimiter (IOS, e.g. ^C), or None if it is
    complete on this line."""
    parts = line.split(maxsplit=2)
    if len(parts) == 2:
        return "EOF"
    rest = parts[2]
    delimiter = "^C" if rest.startswith("^C") else rest[0]
    return None if delimiter in rest[len(delimiter) :] else delimiter


PORT_TEMPLATE = "! port template "


def templated(text):
    """{first line of a port: name of its port template} in a configuration rendered for a push."""
    return {
        block[0]: line.strip().removeprefix(PORT_TEMPLATE)
        for block in blocks(text)
        for line in block[1:]
        if line.strip().startswith(PORT_TEMPLATE)
    }


def template_lines(text, standard):
    """{port: its lines that port templates are about}."""
    spec = standard["blocks"].get("interfaces", {})
    if "template" not in spec:
        return {}
    return {
        block[0].split()[1]: {line.strip() for line in block[1:] if re.match(spec["template"], line)}
        for block in blocks(text)
        if re.match(spec["owns"], block[0])
    }


def owned(text, standard, names=None, ports=()):
    """{block name: [lines]} of the blocks in `names` (default: every block), in the standard's block order.
    A running-config block belongs to the first block in `order` whose `owns` matches its first line; with
    `children` only matching child lines are kept, on `ports` (first lines) also those of `template`. `ignore` patterns are
    removed from every kept line."""
    names = list(standard["order"] if names is None else names)
    if set(names) - set(standard["order"]):
        raise ValueError(f"unknown standard blocks: {sorted(set(names) - set(standard['order']))}")
    found = {name: [] for name in names}
    for block in blocks(text):
        for name in standard["order"]:
            spec = standard["blocks"][name]
            if not re.match(spec["owns"], block[0]):
                continue
            if name in found:
                children = spec.get("children")
                if children and "template" in spec and block[0] in ports:
                    children = f"(?:{children})|(?:{spec['template']})"
                kept = [line for line in block[1:] if children is None or re.match(children, line)]
                found[name].extend([block[0], *kept])
            break
    for name, lines in found.items():
        for pattern in standard.get("ignore", []):
            lines = [re.sub(pattern, "", line).rstrip() for line in lines]
        # `key 7 <secret hidden>`: how the switch scrambles it is no part of the standard.
        lines = [re.sub(rf" \d {HIDDEN}", f" {HIDDEN}", line) for line in lines]
        found[name] = [line for line in lines if line.strip()]
    return {name: found[name] for name in standard["order"] if name in found}


def vlan_ids(text):
    """The reverse of `vlan_list`: `10-11,20` -> [10, 11, 20]; `none` -> []."""
    out = []
    for part in text.split(","):
        if part in ("none", ""):
            continue
        low, _, high = part.partition("-")
        out += range(int(low), int(high or low) + 1)
    return out


def vlan_list(vids, platform="eos"):
    """VLAN IDs the way the switch prints an allowed list: ascending, consecutive runs as ranges (EOS from two
    IDs, `10-11`; IOS from three, `10,11` but `10-12`), and `none` when the list is empty.
    NetBox templates use it as the `vlan_list` filter (netops_netbox plugin)."""
    ordered = sorted({int(v) for v in vids})
    if not ordered:
        return "none"
    shortest = {"eos": 2, "ios": 3}[platform]
    runs, start = [], ordered[0]
    for previous, current in zip(ordered, [*ordered[1:], None], strict=True):
        if current == previous + 1:
            continue
        span = list(range(start, previous + 1))
        runs += [f"{start}-{previous}"] if len(span) >= shortest else [str(v) for v in span]
        start = current
    return ",".join(runs)


# A VLAN with this tag was found on some switch of its site. It belongs to the switches that have or use it; without the
# tag, every switch of the site gets it.
FOUND = "found-on-switch"


def site_vlans(device):
    """The VLANs of the device's site that belong on this device; `site_vlans` in NetBox templates."""
    vlans = device.site.vlans.all()
    if hasattr(vlans, "prefetch_related"):
        vlans = vlans.prefetch_related("tags")
    look = getattr(device, "netops_ports", None)  # what follow.py saw on it last
    here = {int(vid) for vid in look.seen.get("vlans", {})} if look else set()
    for port in device.interfaces.all():
        here |= {vlan.vid for vlan in (port.untagged_vlan, *port.tagged_vlans.all()) if vlan}

    def found(vlan):
        return hasattr(vlan, "tags") and any(tag.slug == FOUND for tag in vlan.tags.all())

    return [vlan for vlan in vlans if vlan.vid != 1 and (vlan.vid in here or not found(vlan))]


# What the standard's configlets may use besides Jinja's own filters.
FILTERS = {
    "vlan_list": vlan_list,
    "site_vlans": site_vlans,
    "secret": secret,
    "hide_secrets": hide_secrets,
}


def text(sections):
    """The lines of `owned()` as configuration text."""
    return "".join(line + "\n" for lines in sections.values() for line in lines)


def cloudvision(platform, config):
    """True when an EOS switch streams to CloudVision: its configuration belongs there, a push would fight it."""
    return platform == "eos" and any(
        block[0] == "daemon TerminAttr"
        and re.search(r"-cv\w+[ =]|-ingestgrpcurl[ =]", "\n".join(block))
        for block in blocks(config)
    )


CLOUDVISION = (
    "CloudVision manages this switch (daemon TerminAttr): change it there, or add it to cloudvision_exceptions in "
    "inventory/onboarding.yml by pull request"
)

# A NetBox device with this tag has a merged baseline: its ports and VLANs in NetBox are what the switch has.
MANAGED = "netbox-managed"

ALLOWED = "switchport trunk allowed vlan "
LONGEST = 200  # characters of a VLAN list on one line; IOS cuts a line off at about 250


def _short_lists(changes, running):
    """A long allowed list as `add` and `remove` lines: it fits the CLI, and the trunk never loses a VLAN it keeps."""
    have = {
        block[0]: next((s for s in map(str.strip, block) if s.startswith(ALLOWED)), None)
        for block in blocks(running)
    }
    out = []
    for change in changes:
        old = have.get(change["parents"][0]) if change["parents"] else None
        lines = []
        for line in change["lines"]:
            if len(line) <= LONGEST or ALLOWED not in line:
                lines.append(line)
            elif line.startswith("no "):
                lines.append("no " + ALLOWED.strip())
            else:
                want = set(vlan_ids(line.removeprefix(ALLOWED)))
                now = set(vlan_ids(old.removeprefix(ALLOWED))) if old else set()
                verbs = [("add", want - now), ("remove", now - want)]
                for verb, vids in verbs:
                    for number, part in enumerate(_chunks(vids)):
                        first = not now and not number  # there is no list to add to yet
                        lines.append(f"{ALLOWED}{'' if first else verb + ' '}{part}")
        out.append(change | {"lines": lines})
    return out


def _chunks(vids):
    """VLAN lists of at most LONGEST characters that together name `vids`."""
    out = []
    for part in vlan_list(vids).split(",") if vids else []:
        if out and len(out[-1]) + len(part) < LONGEST - len(ALLOWED):
            out[-1] += "," + part
        else:
            out.append(part)
    return out


def _host(platform):
    from hier_config import Host
    from hier_config.options import options_for

    if platform not in HIER_OS:
        raise ValueError(f"no section rules for platform {platform}")
    options = copy.deepcopy(options_for(HIER_OS[platform]))
    options["idempotent_commands"] = options.get("idempotent_commands", []) + IDEMPOTENT
    options["negation_negate_with"] = options.get("negation_negate_with", []) + NEGATE_WITH
    return Host("device", HIER_OS[platform], options)


def remediation(platform, running, intended):
    """The ordered changes that turn `running` into `intended` (both owned-section text):
    [{"parents": [...], "lines": [...]}]. Top-level additions first, then nested changes, then top-level
    removals (a VLAN is created before a port uses it and removed after the last port left it)."""
    host = _host(platform)
    host.load_running_config(running)
    host.load_generated_config(intended)
    first, nested, last = [], [], []
    for child in host.remediation_config().children:
        if child.children:
            nested.append(
                {"parents": [child.text], "lines": [_negated(c.text) for c in child.children]}
            )
        else:
            (last if child.text.startswith("no ") else first).append(_negated(child.text))
    # `ntp server X` becomes `ntp server X prefer`: removing the old line afterwards would take the new one with it.
    replaced = {_object(line) for line in first}
    first[:0] = [line for line in last if _object(line.removeprefix("no ")) in replaced]
    last = [line for line in last if line not in first]
    out = [{"parents": [], "lines": first}] if first else []
    out += nested
    out += [{"parents": [], "lines": last}] if last else []
    return out


def _object(line):
    """What a line is about: up to and with its first address, `ntp server 192.0.2.1`, or all of it."""
    found = re.match(r".*?\b\d+\.\d+\.\d+\.\d+", line)
    return found[0] if found else line


def _negated(line):
    """`no 10 permit host X` as `no 10`, and `no ... key 7 HASH` without the key: the switch wants no more, and a plan is no
    place for one."""
    line = re.sub(r"^no (\d+) (?:permit|deny|remark)\b.*", r"no \1", line)
    return re.sub(r"^no (.* )?key (?:\d |<secret ).*", lambda m: f"no {m[1] or 'key'}".rstrip(), line)


def masked(text):
    """Lines without the passwords the switch showed, for people to read."""
    return re.sub(
        r"(?<!<)\b(key|password|secret|community|md5|sha\d*|aes\d*|des)( \d| sha512)? (?!<secret)[^\s<]\S*",
        rf"\1 {HIDDEN}",
        text,
    )


def render(changes):
    """Configuration text of `remediation()` output, the way an engineer would type it."""
    out = []
    for change in changes:
        indent = " " * (3 * len(change["parents"]))
        out += change["parents"] + [indent + line for line in change["lines"]]
    return "".join(line + "\n" for line in out)


def uncovered(running_config, standard):
    """[(first line of the block, line)] no block of the standard owns: nothing compares or pushes them."""
    out = []
    for block in blocks(running_config):
        spec = next(
            (
                s
                for s in map(standard["blocks"].get, standard["order"])
                if re.match(s["owns"], block[0])
            ),
            None,
        )
        if spec is None:
            out += [(block[0], line) for line in block]
        elif children := spec.get("children"):
            out += [(block[0], line) for line in block[1:] if not re.match(children, line)]
    return out


def highlight(running_config, standard, intended_config):
    """The whole running configuration as [(mark, line)]: `-` for a line a push would remove, `+` for one it would add,
    a space for all others. Lines no pushed block owns are never marked."""
    names, ports = standard.get("push", []), templated(intended_config)
    now = {
        block[0]: (name, block[1:])
        for name, lines in owned(running_config, standard, names, ports).items()
        for block in heads(lines)
    }
    want = {
        block[0]: (name, block[1:])
        for name, lines in owned(intended_config, standard, names, ports).items()
        for block in heads(lines)
    }

    def same(head):
        return head in want and _words(now[head][1]) == _words(want[head][1])

    rows, after, ports = [], {}, None
    for block in _split(running_config):
        forms = [block] if _comment(block[0]) else _one_form(block)
        if ports is None and block[0].startswith("interface "):
            ports = len(rows)
        if all(form[0] not in now or same(form[0]) for form in forms):
            rows += [(" ", line) for line in block]
        else:
            for form in forms:
                if form[0] not in now:
                    rows += [(" ", line) for line in form]
                elif form[0] not in want:
                    rows += [("-", line) for line in form]
                else:
                    rows += _marked(form, now[form[0]][1], want[form[0]][1])
        for form in forms:
            if form[0] in now:
                after[now[form[0]][0]] = len(rows)
    new = {}
    for head, (name, lines) in want.items():
        if head not in now:
            new.setdefault(name, []).extend(("+", line) for line in (head, *lines))
    first = len(rows) if ports is None else ports
    for name in sorted(new, key=lambda name: after.get(name, first), reverse=True):
        place = after.get(name, first)
        rows[place:place] = new[name]
    return rows


def _words(lines):
    return {line.strip() for line in lines}


def _marked(block, have, want):
    """One changed block: `have` and `want` are the lines a push owns in it, now and afterwards."""
    old, wanted = _words(have), _words(want)
    added = [line for line in want if line.strip() not in old]
    rows, place = [(" ", block[0])], 1
    for line in block[1:]:
        text = line.strip()
        gone = text in old and text not in wanted
        rows.append(("-" if gone else " ", line))
        kind = next((prefix for prefix in ONE_VALUE if text.startswith(prefix)), None)
        if gone and kind:
            for new in [line for line in added if line.strip().startswith(kind)]:
                rows.append(("+", new))
                added.remove(new)
        if text in old:
            place = len(rows)
    rows[place:place] = [("+", line) for line in added]
    return rows


def changed_blocks(rows):
    """Only the blocks of `highlight()` that have a marked line."""
    out = []
    for mark, line in rows:
        if not out or not line[:1].isspace():
            out.append([])
        out[-1].append((mark, line))
    return [row for block in out if any(mark != " " for mark, _ in block) for row in block]


def refuse_unmatched(platform, standard, running, intended):
    """A block a push owns must exist on both sides: NetBox never adds or removes a physical interface, and a
    switch block missing from NetBox is a data gap to fix in NetBox, not a line to negate on the switch."""
    problems = []
    for name in standard.get("push", []):
        if name == "vlans" or name not in intended:
            continue
        have = {lines[0] for lines in heads(running.get(name, []))}
        want = {lines[0] for lines in heads(intended.get(name, []))}
        if have - want:
            problems.append(f"{name}: on the switch, not in NetBox: {', '.join(sorted(have - want))}")
        if want - have:
            problems.append(f"{name}: in NetBox, not on the switch: {', '.join(sorted(want - have))}")
    if problems:
        raise ValueError("; ".join(problems))


def refuse_lockout(standard, running, changes, address, uplinks):
    """Refuse changes that could cut the switch off or strand a VLAN's users. `running` is the full configuration,
    `address` the one the switch is managed on, `uplinks` its ports with a documented cable to another network device
    (none documented: every port that could be the way in)."""
    ports = {
        block[0].removeprefix("interface "): [line.strip() for line in block[1:]]
        for block in blocks(running)
        if block[0].startswith("interface ")
    }
    holder = None
    if address:
        own = re.compile(rf"ip(?:v6)? address {re.escape(address)}(?:[ /]|$)")
        holder = next((name for name, lines in ports.items() if any(map(own.match, lines))), None)
    svi = re.fullmatch(r"Vlan(\d+)", holder or "")
    vlan = int(svi[1]) if svi else None

    def allowed(lines):
        line = next((s for s in lines if s.startswith(ALLOWED)), None)
        return None if line is None else set(vlan_ids(line.removeprefix(ALLOWED)))

    def carries(lines):
        if "switchport mode trunk" in lines:
            return allowed(lines) is None or vlan in allowed(lines)
        return vlan is not None and f"switchport access vlan {vlan}" in lines

    if holder and re.fullmatch(r"Management\d+(?:/\d+)?|GigabitEthernet0/0|FastEthernet0", holder):
        ways = set()  # its own management port: no change here can cut it off
    elif uplinks:
        ways = set(uplinks)
    elif vlan:
        ways = {name for name, lines in ports.items() if carries(lines)}
    else:
        ways = {name for name, lines in ports.items() if "no switchport" in lines}
    if holder and not svi:
        ways.add(holder)
    problems = []
    for change in changes:
        name = change["parents"][0].removeprefix("interface ") if change["parents"] else None
        before = ports.get(name, [])
        lines = change["lines"]
        if any("switchport " in line for line in lines) and any(
            s.startswith("channel-group ") for s in before
        ):
            problems.append(
                f"{name} belongs to a port-channel: its VLANs must be those of the port-channel, which NetBox does not push"
            )
        if name not in ways:
            continue
        for line in lines:
            drops = (
                line.startswith(ALLOWED)
                and vlan
                and carries(before)
                and vlan not in vlan_ids(line.removeprefix(ALLOWED))
            )
            if drops or re.match(
                r"shutdown$|(?:no )?switchport (?:mode|access vlan|trunk native vlan)"
                r"|(?:authentication|access-session|dot1x) port-control|spanning-tree bpduguard enable",
                line,
            ):
                problems.append(f"{name} may be the way to this switch, change it by hand: {line}")
    gone = {
        int(m[1])
        for c in changes
        if not c["parents"]
        for s in c["lines"]
        if (m := re.fullmatch(r"no vlan (\d+)", s))
    }
    owns, children = (standard["blocks"].get("interfaces", {}).get(key) for key in ("owns", "children"))
    for name, lines in ports.items() if gone else ():
        if m := re.fullmatch(r"Vlan(\d+)", name):
            used = {int(m[1])}
        else:
            mine = owns and re.match(owns, f"interface {name}")
            used = set()
            for line in lines:
                if mine and children and re.match(children, " " + line):
                    continue
                if m := re.search(r"\bvlan ([\d,-]+)$|\bdot1q (?:vlan )?(\d+)", line, re.I):
                    used |= set(vlan_ids(m[1] or m[2]))
        for vid in sorted(gone & used):
            problems.append(
                f"VLAN {vid} is still used by {name}, which NetBox does not push: remove it there first"
            )
    if problems:
        raise ValueError("; ".join(problems))


def refuse_without_undo(platform, running):
    if platform == "ios" and not any(
        block[0] == "archive" and any(line.strip().startswith("path ") for line in block[1:])
        for block in blocks(running)
    ):
        raise ValueError(
            "the switch could not undo a change that cuts it off, because it has no configuration archive: add `archive`, "
            "` path flash:netops-archive`, ` maximum 5` first"
        )


def refuse_unready(running, changes):
    """802.1X on a port of a switch that cannot ask ClearPass keeps everybody out."""
    asks = re.compile(r"(?:authentication|access-session|dot1x) port-control ")
    if any(asks.match(line) for change in changes for line in change["lines"]) and (
        missing := [
            line
            for line in ("dot1x system-auth-control", "aaa authentication dot1x")
            if not re.search(rf"^{line}\b", running, re.M)
        ]
    ):
        raise ValueError(
            f"802.1X is not set up on this switch, so nobody could sign in on these ports; missing: {', '.join(missing)}"
        )


def heads(lines):
    """Group owned lines into [first line, children...] blocks."""
    out = []
    for line in lines:
        if line[:1].isspace() and out:
            out[-1].append(line)
        else:
            out.append([line])
    return out


def parse(owned):
    """{vlans: {vid: name}, ports: {name: {description, enabled, mode, untagged, tagged}}, dynamic: [port], implicit:
    [port]} from owned blocks. dynamic: the switch negotiates the mode, which NetBox cannot express. implicit: an
    access VLAN without a mode line, so a push would add `switchport mode access` (IOS)."""
    dynamic, implicit = [], []
    vlans, ports = {}, {}
    for block in heads(owned.get("vlans", [])):
        vid = int(block[0].split()[1])
        names = [line.split(None, 1)[1] for line in block[1:] if line.strip().startswith("name ")]
        vlans[vid] = names[0] if names else f"VLAN{vid:04d}"
    for block in heads(owned.get("interfaces", [])):
        lines = [line.strip() for line in block[1:]]
        value = {
            "description": next(
                (line.split(None, 1)[1] for line in lines if line.startswith("description ")), ""
            ),
            "enabled": "shutdown" not in lines,
            "mode": None,
            "untagged": None,
            "tagged": [],
        }
        settings = {
            m.group(1): m.group(2)
            for line in lines
            if (m := re.match(r"switchport (.+?) (\S+)$", line))
        }
        if settings.get("mode") == "trunk":
            allowed = settings.get("trunk allowed vlan")
            value["mode"] = "tagged" if allowed is not None else "tagged-all"
            value["tagged"] = vlan_ids(allowed) if allowed is not None else []
            value["untagged"] = (
                int(settings["trunk native vlan"]) if "trunk native vlan" in settings else None
            )
        elif "access vlan" in settings or settings.get("mode") == "access":
            # IOS prints `switchport mode access` alone for an access port in VLAN 1 (NetBox: no untagged VLAN).
            value["mode"] = "access"
            value["untagged"] = int(settings["access vlan"]) if "access vlan" in settings else None
        name = block[0].split()[1]
        if any(line.startswith("switchport mode dynamic") for line in lines):
            dynamic.append(name)
        elif "access vlan" in settings and "mode" not in settings:
            implicit.append(name)
        ports[name] = value
    return {"vlans": vlans, "ports": ports, "dynamic": dynamic, "implicit": implicit}


def plan(
    platform,
    standard,
    running_config,
    intended_config,
    address=None,
    uplinks=(),
    exception=False,
    names=(),
    resend=False,
):
    """Everything a push needs, from two full configurations (the switch's running config and what NetBox
    renders): the owned text on both sides, the changes, and the rollback (the changes back). `names`: the blocks to
    push, by default the standard's `push`. `resend`: also the lines with a password that are there already."""
    if cloudvision(platform, running_config) and not exception:
        raise ValueError(CLOUDVISION)
    names = list(names or standard.get("push", []))
    if not names:
        raise ValueError(f"the {platform} standard pushes no blocks")
    allowed = [*standard.get("push", []), *standard.get("offer", [])]
    if refused := sorted(set(names) - set(allowed)):
        raise ValueError(
            f"the {platform} standard does not offer {', '.join(refused)} for pushing, only {', '.join(allowed)}"
        )
    if (
        platform == "ios"
        and "vlans" in names
        and not re.search(r"^vtp mode (?:transparent|off)\s*$", running_config, re.M)
    ):
        raise ValueError(
            "the switch is a VTP server or client, so its running-config does not list its VLANs and a push "
            "could not check them: set `vtp mode transparent` first"
        )
    refuse_without_undo(platform, running_config)
    ports = templated(intended_config)
    intended = owned(intended_config, standard, names, ports)
    running = _same_secrets(owned(running_config, standard, names, ports), intended, resend)
    refuse_unmatched(platform, standard, running, intended)
    changes = remediation(platform, text(running), text(intended))
    refuse_lockout(standard, running_config, changes, address, uplinks)
    refuse_unready(running_config, changes)
    back = remediation(platform, text(intended), text(running))
    for change in back:
        change["lines"] = [masked(line) for line in change["lines"]]
    return {
        "blocks": names,
        "running": text(running),
        "intended": text(intended),
        "changes": _short_lists(changes, text(running)),
        "rollback": _short_lists(back, text(intended)),
    }
