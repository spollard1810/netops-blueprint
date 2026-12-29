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

People keep changing switches by hand, and a push never takes that back. So every line has three values: what the switch
has, what NetBox says now, and what both had when they last agreed (`settle`; NetBox keeps it). NetBox's value is sent only
where NetBox changed it since then and the switch did not (`merge`). What was changed on the switch stays, and is listed.
What both changed is refused until a person has chosen.

A template writes a password as `{{ 'tacacs' | secret }}`. That becomes `<secret tacacs>` here, and the job puts the value
from OpenBao in its place in the moment it sends the line (automation/write/_send.yml). A switch shows its passwords only
scrambled, so two lines that differ only there count as the same.

Needs only the standard library and hier_config 2.3.1 (the version netbox-config-diff installs in NetBox).
"""

import copy
import re
from collections import Counter
from ipaddress import IPv4Address
from itertools import compress, groupby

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
    "switchport voice vlan ",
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
# Remove a description or a name without repeating its old text.
NEGATE_WITH = [
    {"lineage": [{"startswith": "interface"}, {"startswith": "description "}], "use": "no description"},
    {"lineage": [{"startswith": "vlan "}, {"startswith": "name "}], "use": "no name"},
]


# What a line is about. Of two lines about the same thing the later one replaces the other on the switch.
SUBJECT = re.compile(
    r"(?:description|name|hostname|key|address ipv[46]|snmp-server (?:contact|location|chassis-id)"
    r"|switchport (?:mode|access vlan|voice vlan|trunk (?:allowed|native) vlan)"
    r"|(?:authentication|access-session|dot1x) (?:host-mode|order|priority|port-control|violation|pae|timeout \S+)"
    r"|\d+(?= (?:permit|deny|remark)\b)"
    r"|(?:ntp server|logging(?: vrf \S+)? host|ip name-server|(?:tacacs|radius)-server host)(?: vrf \S+)?(?: ip(?:v6)?)? \S+)(?= |$)"
    r"|.*?(?:\b\d+\.\d+\.\d+\.\d+|(?<![\w:])(?=[0-9a-fA-F]*:[0-9a-fA-F]*:)[0-9a-fA-F:]+)"  # up to an IPv4 or IPv6 address
)

SECRET = re.compile(r"<secret ([a-z][a-z0-9_-]*)>")
HIDDEN = "<secret hidden>"  # what the copies without passwords have in their place
# Values that exist only in examples: documentation addresses (RFC 5737, 3849, 9637), reserved names (RFC 2606) and
# the contact standards/contexts/global.yml is shipped with, as a line of a switch and as a value of the standard
# (tools/standards.py names those). No switch gets them.
PLACEHOLDER = re.compile(
    r"(?<![\d.])(?:192\.0\.2|198\.51\.100|203\.0\.113)\.\d{1,3}(?!\.?\d)"
    r"|(?<![\w:])(?:2001:0?db8|3fff:(?:0?[0-9a-f]{1,3})?):"
    r"|(?:\bexample\.(?:com|net|org|internal)|\.(?:example|invalid))(?![\w-]|\.\w)"
    r"|^snmp(?:-server contact|\.contact:) network-lab(?: \(|$)",
    re.I,
)
# Lines whose value anybody who edits NetBox can write. A password's name there would
# put the password itself where every reader sees it.
FREE_TEXT = re.compile(
    r"\s*(?:no )?(?:(?:description|name|snmp-server (?:contact|location|chassis-id))\b|(?:\d+ )?remark\b)"
)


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


def not_empty(status, tags, archived):
    """Why a switch gets no starting configuration, or "". That is for an empty one: pasted into a switch in use it would put
    back everything people changed there since. `archived`: there is a backup of it."""
    if MANAGED in tags or archived:
        return (
            "it is in use: NetBox pushes to it"
            if MANAGED in tags
            else "it is in use: there is a backup of it"
        )
    if status not in ("planned", "staged"):
        return f"its status in NetBox is {status}, and a new switch is Planned or Staged until it is built in"
    return ""


# What `sh setup.sh connect-config` and NetBox's Connect a switch know (standards/connect/).
CONNECT = {
    "ios": "Cisco Catalyst (IOS, IOS XE)",
    "nxos": "Cisco Nexus (NX-OS)",
    "eos": "Arista (EOS)",
    "aoscx": "Aruba CX (AOS-CX)",
    "aos": "Aruba, older (ArubaOS-Switch)",
}
CONNECT_USER = "netops-snmp"


def connect(render, kind, server, vrf="", user=CONNECT_USER):
    """{part: text} for a switch in use: what to know and to look at first, the lines to paste, how to check them, how to take them away."""
    if kind not in CONNECT:
        raise ValueError(f"no lines for {kind!r}. There are some for: {', '.join(CONNECT)}")
    try:
        address = IPv4Address(server)
        usable = not (address.is_unspecified or address.is_loopback or address.is_multicast)
    except ValueError:
        usable = False
    if not usable or PLACEHOLDER.search(server):
        raise ValueError(f"{server or 'nothing'} is not the address of this platform")
    # They go into lines of a switch: one name each, and nothing that starts another command.
    for what, text in (("VRF", vrf or "x"), ("SNMP user", user)):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", text):
            raise ValueError(f"{text!r} is no name of a {what}")
    about = {"kind": kind, "server": server, "vrf": vrf, "user": user}
    return {part: render(about | {"part": part}) for part in ("note", "look", "add", "check", "remove")}


def example_lines(text):
    """The lines that still have a value from the examples."""
    return [line for line in map(str.strip, text.splitlines()) if PLACEHOLDER.search(line)]


def _refuse_secret_in_text(lines):
    for line in lines:
        if FREE_TEXT.match(line) and SECRET.search(line):
            raise ValueError(
                f"refusing {line.strip()[:80]!r}: a description or name cannot hold a password, so take it out of NetBox "
                "and off the switch"
            )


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


KIND = r"(?:\d|8a|sha512)"  # how a password may be scrambled stands before it


def _secret_pattern(line):
    around = [re.escape(part) for part in SECRET.split(line.strip())[::2]]
    return re.compile(rf"(?:{KIND} )?(?:<secret hidden>|\S+)".join(around))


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


# Lists whose order says nothing: EOS sorts servers.
LISTS = (
    "ntp server ",
    r"logging (?:vrf \S+ )?(?:host|server) ",
    "ip name-server ",
)


def comparable(text):
    """The lines of a configuration for comparing two of them line by line: `blocks()`, and each of LISTS in one order."""

    def which(block):
        return next((start for start in LISTS if re.match(start, block[0])), "")

    return [
        line
        for name, run in groupby(blocks(text), which)
        for block in (sorted(run) if name else run)
        for line in block
    ]


def spelled(text, name):
    """`text` with the switch's own name as NetBox writes it, where it is the same one (the import makes sw-hq-01 of SW-HQ_01, and
    a backup takes both for the same). Another name stays, so it shows."""

    def simple(value):
        return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")

    return re.sub(
        r'(?m)^((?:hostname|switchname|snmp-server chassis-id) )"?([^\s"]+)"?[ \t]*$',
        lambda line: line[1] + name if simple(line[2].split(".")[0]) == simple(name) else line[0],
        text,
    )


def _one_form(block):
    """`vlan 20,30` (VLANs with default names share a line) becomes one block per VLAN, `ip name-server A B` (IOS XE) one line
    per server, and an IOS trunk list continued on `switchport trunk allowed vlan add ...` lines becomes one line."""
    group = re.fullmatch(r"vlan (\d[\d,-]*[,-]\d+)", block[0])
    if group:
        return [[f"vlan {vid}", *block[1:]] for vid in vlan_ids(group[1])]
    servers = re.fullmatch(
        r"(ip name-server (?:vrf \S+ )?)([\da-f.:]+(?: [\da-f.:]+)+)", block[0], re.I
    )
    if servers:
        return [[servers[1] + server] for server in servers[2].split()]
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


LONGEST_BANNER = 100  # lines; one that does not end by then is taken for none, or it would hide the rest of the configuration


def without_banners(text):
    """The configuration with an empty line for each line of a banner: what people read there, "Access denied" or "your password",
    is neither an answer of the switch nor a password."""
    lines, index = text.split("\n"), 0
    while index < len(lines):
        line, start = lines[index].rstrip(), index
        index += 1
        if not re.match(r"banner \S", line):
            continue
        end = _banner_end(line)
        body = lines[index : index + LONGEST_BANNER]
        if end is not None:
            stop = next(
                (
                    n
                    for n, x in enumerate(body, 1)
                    if (x.strip() == "EOF" if end == "EOF" else end in x)
                ),
                None,
            )
            if stop is None:
                continue
            index += stop
        lines[start:index] = [""] * (index - start)
    return "\n".join(lines)


def answered(config):
    """Whether this is a whole running configuration, and not what a switch says instead of one."""
    return bool(re.search(r"(?im)^(?:hostname|switchname)\s+\S+", config)) and not re.search(
        r"(?im)^(?:%|invalid input|access denied)|--more--", without_banners(config)
    )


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
        block[0].split()[1]: {
            line.strip() for line in compress(block[1:], _owns(block, spec["template"]))
        }
        for block in blocks(text)
        if re.match(spec["owns"], block[0])
    }


def _owns(block, pattern):
    """For each line in a block whether it is one `pattern` is about (None: all are). Not one inside another line: a service
    instance has a description of its own. Nor what a routed port has left from its time as a switchport."""
    routed = "no switchport" in map(str.strip, block)
    out, inside = [], None
    for line in block[1:]:
        depth = len(line) - len(line.lstrip())
        if inside is None or depth <= inside:
            inside = None
            mine = pattern is None or bool(re.match(pattern, line))
            if not mine and not line.lstrip().startswith("!"):
                inside = depth
            out.append(mine and not (pattern and routed and line.strip().startswith("switchport ")))
        else:
            out.append(False)
    return out


def owned(text, standard, names=None, ports=()):
    """{block name: [lines]} of the blocks in `names` (default: every block), in the standard's block order.
    A running-config block belongs to the first block in `order` whose `owns` matches its first line; with
    `children` only matching child lines are kept, on `ports` (first lines) also those of `template`. `ignore` patterns are
    removed from every kept line. VLAN 1 is on every switch and in no list of NetBox's, so it is nobody's."""
    names = list(standard["order"] if names is None else names)
    if set(names) - set(standard["order"]):
        raise ValueError(f"unknown standard blocks: {sorted(set(names) - set(standard['order']))}")
    found = {name: [] for name in names}
    for block in blocks(text):
        for name in standard["order"] if block[0] != "vlan 1" else ():
            spec = standard["blocks"][name]
            if not re.match(spec["owns"], block[0]):
                continue
            if name in found:
                children = spec.get("children")
                if children and "template" in spec and block[0] in ports:
                    children = f"(?:{children})|(?:{spec['template']})"
                found[name].extend([block[0], *compress(block[1:], _owns(block, children))])
            break
    for name, lines in found.items():
        for pattern in standard.get("ignore", []):
            lines = [re.sub(pattern, "", line).rstrip() for line in lines]
        # `key 7 <secret hidden>`: how the switch scrambles it is no part of the standard.
        lines = [re.sub(rf" {KIND} {HIDDEN}", f" {HIDDEN}", line) for line in lines]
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


FOUND_LINE = "! found on switches: vlan "


def _found(text):
    """First lines of the VLANs with that tag in a configuration rendered for a push (standards/root.j2). Nobody ordered them for
    every switch: one that has not got such a VLAN differs in nothing, and gets it with the first port that needs it."""
    line = re.search(rf"^{FOUND_LINE}([\d,-]+)$", text, re.M)
    return {f"vlan {vid}" for vid in vlan_ids(line[1])} if line else set()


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


CLOUDVISION = "CloudVision manages this switch (daemon TerminAttr): change it there"

# A NetBox device with this tag has a merged baseline: its ports and VLANs in NetBox are what the switch has.
MANAGED = "netbox-managed"
# The one config template that is reviewed in Git (tools/standards.py makes it from standards/root.j2).
TEMPLATE = "Configuration standard"

ALLOWED = "switchport trunk allowed vlan "
LONGEST = 200  # characters of a VLAN list on one line; IOS cuts a line off at about 250


def _short_lists(changes, running):
    """An allowed list as `add` and `remove` lines: that shows what changes, fits the CLI, and never takes away a VLAN the
    trunk keeps, not even one somebody adds in the moment before the lines are sent."""
    have = {
        block[0]: next((s for s in map(str.strip, block) if s.startswith(ALLOWED)), None)
        for block in blocks(running)
    }
    out = []
    for change in changes:
        old = have.get(change["parents"][0]) if change["parents"] else None
        lines = []
        for line in change["lines"]:
            want = _vids(line)
            if ALLOWED not in line or want == set():
                lines.append(line)
            elif want is None:
                lines.append("no " + ALLOWED.strip())
            else:
                now = _vids(old) or set()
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
    """The ordered changes that turn `running` into `intended` (both owned-section text): [{"parents": the lines they are
    typed under, "lines": [...]}]. Top-level additions first, then nested changes, then top-level removals (a VLAN is created
    before a port uses it and removed after the last port left it)."""
    host = _host(platform)
    host.load_running_config(running)
    host.load_generated_config(intended)
    first, nested, last = [], [], []
    for child in host.remediation_config().children:
        if child.children:
            nested += _inside(child, [])
        else:
            (last if child.text.startswith("no ") else first).append(_negated(child.text))
    # `ntp server X` becomes `ntp server X prefer`: removing the old line afterwards would take the new one with it.
    replaced = {_subject(line) for line in first}
    first[:0] = [line for line in last if _subject(line.removeprefix("no ")) in replaced]
    last = [line for line in last if line not in first]
    out = [{"parents": [], "lines": first}] if first else []
    out += nested
    out += [{"parents": [], "lines": last}] if last else []
    # hier_config makes one blank of several.
    said = {" ".join(line.split()): line.strip() for line in intended.splitlines()}
    return [change | {"lines": [said.get(line, line) for line in change["lines"]]} for change in out]


def unfinished(planned, needed, running_config):
    """Of the changes a switch still needs those a job sent. What NetBox got after the plan was approved, or somebody typed about
    something else, does not make a push fail."""
    there = {block[0]: [line.strip() for line in block] for block in blocks(running_config)}
    firsts = list(there)

    def has(parents, line):
        lines = there.get(parents[0], []) if parents else firsts
        found = re.fullmatch(rf"(no )?{ALLOWED.strip()}(?: (add|remove))?(?: ([\d,-]+|none))?", line)
        if found and not found[1] and found[3]:
            now = next((_vids(one) for one in lines if one.startswith(ALLOWED)), None)
            vids = set(vlan_ids(found[3])) if found[3] != "none" else set()
            now = set(range(1, 4095)) if now is None else now
            return {"add": vids <= now, "remove": not vids & now}.get(found[2], vids == now)
        if line.startswith("no "):
            gone = line.removeprefix("no ")
            return not any(one == gone or one.startswith(gone + " ") for one in lines)
        return any(same_line(line, one) for one in lines)

    sent = {}
    for change in planned:
        for line in change["lines"]:
            key = tuple(change["parents"]), _subject(line.removeprefix("no "))
            sent.setdefault(key, []).append(line)
    out = []
    for change in needed:
        lines = [
            line
            for line in change["lines"]
            if any(
                not has(change["parents"], one)
                for one in sent.get((tuple(change["parents"]), _subject(line.removeprefix("no "))), [])
            )
        ]
        out += [change | {"lines": lines}] if lines else []
    return out


def _inside(line, parents):
    """The changes under a line, in the order they are typed: a class in a policy has lines of its own."""
    parents, out = [*parents, line.text], []
    for child in line.children:
        if child.children:
            out += _inside(child, parents)
        elif out and out[-1]["parents"] == parents:
            out[-1]["lines"].append(_negated(child.text))
        else:
            out.append({"parents": parents, "lines": [_negated(child.text)]})
    return out


def _subject(line):
    """What a line is about: `ntp server 192.0.2.1`, `switchport mode`, or all of it."""
    line = line.strip()
    found = SUBJECT.match(line)
    return found[0] if found else line


def _negated(line):
    """`no 10 permit host X` as `no 10`, and `no ... key 7 HASH` without the key: the switch wants no more, and a plan is no
    place for one."""
    line = re.sub(r"^no (\d+) (?:permit|deny|remark)\b.*", r"no \1", line)
    line = re.sub(r"^(no ntp authentication-key \d+) .*", r"\1", line)
    return re.sub(
        rf"^no (.* )?key (?:{KIND} |<secret ).*", lambda m: f"no {m[1] or 'key'}".rstrip(), line
    )


# Words a password follows, perhaps after the way it is scrambled. Before that of NTP and OSPF come the number of the key and
# the algorithm.
SHOWN = re.compile(
    r"\b((?:authentication|message-digest)-key[ \t]+\d+[ \t]+[a-z][\w-]*(?:[ \t]+(?:\d|8a)(?=[ \t]))?)[ \t]+(<secret [^>]*>|\S+)"
    r"|\b(key-string|authentication[ \t]+text)[ \t]+(<secret [^>]*>|[^\r\n]+)"
    r"|\b(snmp-server host \S+(?:[ \t]+(?:vrf[ \t]+\S+|traps?|informs?|version[ \t]+(?:1|2c)))*)[ \t]+"
    r"(?!(?:version|vrf|traps?|informs?|use-vrf|filter-vrf|source-interface|community|udp-port)\b)(<secret [^>]*>|\S+)"
    r"|(?<!<)\b(key|password|secret|community|md5|sha[\d-]*|aes[\d-]*|des)(?:[ \t]+(?:\d|8a|sha512)(?=[ \t]))?"
    r"[ \t]+(?!key-string\b)(<secret [^>]*>|\S+)",
    re.I,
)
KEY_NUMBER = re.compile(
    r"\s*(?:no )?s?ntp (?:server|peer|trusted-key)\b", re.I
)  # `key 5` there is the number of a key


def masked(text):
    """Lines without the passwords the switch showed, for people to read."""

    def hidden(found):
        words, value = filter(None, found.groups())
        return found[0] if value.startswith("<secret ") else f"{words} {HIDDEN}"

    return "".join(
        line if KEY_NUMBER.match(line) or FREE_TEXT.match(line) else SHOWN.sub(hidden, line)
        for line in text.splitlines(keepends=True)
    )


def _vids(line):
    """The VLANs of an allowed list; None when the line is not one."""
    found = re.fullmatch(rf"{ALLOWED}([\d,-]+|none)", (line or "").strip())
    return set(vlan_ids(found[1])) if found else None


def _plain(line):
    """A line for comparing, and as NetBox keeps it: without its password, and a VLAN list always written the same way."""
    line = line.rstrip()
    if (vids := _vids(line)) is not None:
        return line[: line.index(ALLOWED)] + ALLOWED + vlan_list(vids)
    line = SECRET.sub(HIDDEN, line)
    if FREE_TEXT.match(line):
        return line[: len(line) - len(line.lstrip())] + " ".join(line.split())
    return re.sub(rf" {KIND} {HIDDEN}", f" {HIDDEN}", masked(line))


def _words(lines):
    """What one line or several say; nothing for None."""
    return {_plain(line).strip() for line in ([lines] if isinstance(lines, str) else lines or [])}


def _slots(have, want, base, line=lambda item: item):
    """[what the switch has, what NetBox says, what both had] for each thing one of them speaks about, None where one is
    silent. NetBox's order comes first: it is the order in which lines are sent. Where one has two lines about the same thing,
    every line stands for itself."""
    sides = [[(item, _plain(line(item)).strip()) for item in side] for side in (have, want, base)]
    several = {
        subject
        for side in sides
        for subject, number in Counter(_subject(words) for _, words in side).items()
        if number > 1
    }
    tables = []
    for side in sides:
        table = {}
        for item, words in side:
            subject = _subject(words)
            key, number = words if subject in several else subject, 0
            while (key, number) in table:  # they differ only in their password
                number += 1
            table[key, number] = item
        tables.append(table)
    keys = dict.fromkeys([*tables[1], *tables[0], *tables[2]])
    return [[table.get(key) for table in tables] for key in keys]


# When both sides changed a value since they last agreed:
ASK = "ask"  # a person has to choose
ADD = "add"  # the switch's stays, but where it has nothing NetBox's comes: blocks somebody chose, and what was never compared
TAKE = "take"  # the other side's: somebody accepts what was changed on the switch
BACK = "back"  # the other side's, whatever it is: NetBox went back to older values (`taken_back`)


def _choose(now, new, old, rule):
    """(what this side gets, whether a person has to choose) for one line, or for lines that belong together: the other side's
    when only that one changed since both agreed, else `rule`."""
    here, there, before = map(_words, (now, new, old))
    if here == there:
        return now, False
    if here == before or (rule == ADD and not here) or (rule in (TAKE, BACK) and there != before):
        return new, False
    return now, rule == ASK and there != before


def _merge(have, want, base, rule, platform):
    """([line the switch gets], [note]) for lines that each stand for themselves."""
    lines, notes = [], []
    for now, new, old in _slots(have, want, base):
        vids = [_vids(line) for line in (now, new, old)]
        if None in vids:
            gets, conflict = _choose(now, new, old, rule)
        else:
            # The VLANs of a trunk are many values: NetBox's own additions and removals are sent, everybody else's stay.
            here, there, before = vids
            wanted, conflict = (here | (there - before)) - (before - there), False
            gets = now if wanted == here else ALLOWED + vlan_list(wanted, platform)
        lines += [gets] if gets else []
        notes += _notes(now, new, gets, conflict)
    return lines, notes


def _notes(now, new, gets, conflict=False):
    """What there is to say about a difference: {state, switch, netbox}. `netbox`: NetBox's is sent. `switch`: that stays as
    somebody made it there. `both`: both changed it, a person has to choose."""
    here, there, then = map(_words, (now, new, gets))
    states = [("both", here, there)] if conflict else []
    states += [("netbox", here, then)] if then != here else []
    states += [("switch", then, there)] if then != there and not conflict else []
    return [{"state": state, "switch": sorted(a), "netbox": sorted(b)} for state, a, b in states]


MODE, ACCESS, TRUNK = "switchport mode ", "switchport access vlan ", "switchport trunk "
IMPLIED = f" {MODE}access "  # the blank at its end tells it from a line somebody wrote
OTHER = "other"
# The VLAN lines with an effect in each mode. A switch keeps those of another mode, and some have a word NetBox has none for
# (`native vlan tag`, `access vlan dynamic`): they stay as they are, and nobody has to look at them.
COUNTS = {
    "": r"(?!)",
    "access": r"switchport (?:mode|access vlan \d+$)",
    "trunk": r"switchport (?:mode|trunk (?:native vlan \d+|allowed vlan (?:[\d,-]+|none))$)",
    OTHER: "",
}


def _mode(platform, lines):
    """What a port is by these lines: `access`, `trunk`, OTHER (the switch negotiates that, or does something NetBox has no word
    for), or "": nothing says so, as for a port without a mode in NetBox."""
    lines = [line.strip() for line in lines]
    said = next((line.removeprefix(MODE) for line in lines if line.startswith(MODE)), "")
    if said:
        return said if said in ("access", "trunk") else OTHER
    # A Catalyst port without a mode becomes a trunk when the other side wants one, and with these lines somebody wants that
    # here. Without a mode an Arista port is an access port.
    if platform == "ios" and any(line.startswith(TRUNK) for line in lines):
        return OTHER
    return "access" if any(line.startswith(ACCESS) for line in lines) else ""


def _port_parts(platform, lines, template=None, left=False):
    """The lines of a port by what they belong to: its own, its VLANs, its port template, and VLAN lines that do not count
    (COUNTS). `left`: NetBox says no mode, so one it has no word for is no difference. An access VLAN without a mode line makes an
    access port too: EOS never prints that mode, IOS only once somebody typed it."""
    own, vlans, others = [], [], []
    for line in lines:
        if template and re.match(template, line):
            others.append(line)
        else:
            vlan = line.strip().startswith(
                (MODE, ACCESS, f"{TRUNK}allowed vlan ", f"{TRUNK}native vlan ")
            )
            (vlans if vlan else own).append(line)
    mode = _mode(platform, vlans)
    counts = re.compile(COUNTS["" if left and mode == OTHER else mode])
    idle = [line for line in vlans if not counts.match(line.strip())]
    vlans = [line for line in vlans if counts.match(line.strip())]
    if mode == "access" and not any(line.strip().startswith(MODE) for line in vlans):
        vlans.append(IMPLIED)
    return own, vlans, others, idle


def _parts_of(platform, sides, netbox, template):
    """`_port_parts` of the three sides, sorted by part; `netbox`: which of them is NetBox's."""
    left = not _mode(platform, sides[netbox])
    parts = (_port_parts(platform, side, template, left) for side in sides)
    return zip(*parts, strict=True)


def _spoken(lines):
    """The lines without those nobody wrote. An access port that loses its VLAN has to say what it is from then on."""
    bare = not any(line.strip().startswith(ACCESS) for line in lines)
    return [line.rstrip() for line in lines if line.rstrip() == line or line == IMPLIED and bare]


def _names(block):
    """The lines in a VLAN. One without a name has the default one, and that counts like any other."""
    if not block or any(line.strip().startswith("name ") for line in block[1:]):
        return (block or [])[1:]
    return [*block[1:], f" name VLAN{int(block[0].split()[1]):04d} "]


def _merge_port(have, want, base, names, template, rule, platform):
    """`_merge` for the lines of one port. `names`: its port template in NetBox now, and when both last agreed."""
    own, vlans, others, idle = _parts_of(platform, (have, want, base), rule != TAKE, template)
    lines, notes = _merge(*own, rule, platform)
    for part, together in (
        # An access port that became a trunk, or another port template: half of each would be a port nobody wanted.
        (vlans, len({_mode(platform, side) for side in vlans}) > 1),
        (others, names[0] != names[1]),
    ):
        now, new, old = part
        if together:
            # The first port template of a port takes over the lines it is about, whatever they are.
            first = part is others and names[1] is None
            gets, conflict = (now if rule == TAKE else new, False) if first else _choose(*part, rule)
            more = _notes(now, new, gets, conflict)
        else:
            gets, more = _merge(*part, rule, platform)
        empty = "access" if platform == "eos" else ""  # what a port without such lines is
        if part is vlans and (_mode(platform, gets) or empty) == (_mode(platform, now) or empty):
            # What does not count stays. In another mode it could begin to, so there it goes.
            said = {_subject(line) for line in gets}
            gets = [*gets, *(line for line in idle[0] if _subject(line) not in said)]
        lines, notes = lines + gets, notes + more
    return _spoken(lines), notes


def _nested(*sides):
    """True when the lines of a side have more than one level."""
    return any(len({len(line) - len(line.lstrip()) for line in side or ()}) > 1 for side in sides)


def _level(lines, *sides):
    """`lines` with one indentation, that of `sides`, which have one each: with two of them some would count as nested."""
    if _nested(*sides):
        return lines
    blank = next((x[: len(x) - len(x.lstrip())] for side in sides for x in side or ()), " ")
    return [blank + line.strip() for line in lines]


def merge(platform, standard, have, want, agreed, ports, exact=False, scope=None, rule=None, found=()):
    """What the switch should have. `have` on the switch and `want` in NetBox are `owned()`, `agreed` is the text of `settle`,
    `ports` the ports with a port template (`templated`). With the two sides changed over and the rule TAKE it is what NetBox
    should say when somebody accepts what was changed on the switch; BACK: `taken_back`.

    {"target": like `owned()`, "notes": [{on, state, switch, netbox}] for every difference between the switch and NetBox,
    "waiting": [first lines]}. `exact`: chosen blocks of the standard come out as NetBox says, whatever the switch has.
    `scope`: of the ports and VLANs only these first lines; what NetBox changed elsewhere is waiting. `found`: `_found`."""
    were = templated(agreed)
    base = owned(agreed, standard, list(want), were)
    target, notes, waiting = {}, [], []
    for name in want:
        pushed = name in standard.get("push", [])
        template = standard["blocks"][name].get("template")
        target[name] = []
        for now, new, old in _slots(*map(heads, (have[name], want[name], base[name])), line=_first):
            head = _first(new or now or old)
            if not (now or new) or not now and head in found:
                continue
            first = name == "interfaces" and not rule and _set_up(now, new, old)
            old = new if first else old
            which = rule or (ADD if not pushed or old is None else ASK)
            if exact and not pushed:
                gets, more = new, _notes(now, new, new)
            elif name == "interfaces" and not (now and new):
                gets, more = now, _notes(now and head, new and head, now and head)
            elif not (now and new):
                gets, conflict = _choose(now, new, old, which)
                more = _notes(now and head, new and head, gets and head, conflict)
            else:
                gets, more = _merge(now[:1], new[:1], (old or [])[:1], which, platform)
                inside = now[1:], new[1:], (old or [])[1:]
                if name == "interfaces":
                    names = ports.get(head), (ports if first else were).get(head)
                    lines, inner = _merge_port(*inside, names, template, which, platform)
                elif _nested(*inside):
                    lines, conflict = _choose(*inside, which)
                    inner = _notes(*inside[:2], lines, conflict)
                else:
                    if name == "vlans":
                        inside = _names(now), _names(new), _names(old)
                    lines, inner = _merge(*inside, which, platform)
                    lines = _spoken(lines)
                gets, more = gets + _level(lines, *inside), more + inner
            if scope is not None and pushed and head not in scope:
                waiting += [head] if any(note["state"] == "netbox" for note in more) else []
                gets, more = now, []
            target[name] += gets or []
            notes += [{"on": _plain(head), **note} for note in more]
    if {"vlans", "interfaces"} <= target.keys() and rule != BACK:
        _add_needed(platform, target, have, want, notes, waiting)
    return {"target": target, "notes": notes, "waiting": waiting}


def _set_up(now, new, old):
    """Whether somebody set a port up on the switch before NetBox had it, as after a port got another name in NetBox: all that
    differs counts as made on the switch, as at the first look."""
    return bool(old is None and new and now and len(now) > 1)


def _first(block):
    return block[0]


def _add_needed(platform, target, have, want, notes, waiting):
    """A port that gets another VLAN needs it on the switch, also when somebody removed it there or it waits for a push."""
    before = {block[0]: block for block in heads(have["interfaces"])}
    needed = set()
    for block in heads(target["interfaces"]):
        needed |= _vlans_of(platform, block) - _vlans_of(platform, before.get(block[0], []))
    present = {block[0] for block in heads(target["vlans"])}
    for block in heads(want["vlans"]):
        if block[0] not in present and int(block[0].split()[1]) in needed:
            target["vlans"] += block
            notes[:] = [note for note in notes if note["on"] != block[0]]
            notes += [{"on": block[0], **note} for note in _notes(None, block[0], block[0])]
            waiting[:] = [head for head in waiting if head != block[0]]


def _vlans_of(platform, block):
    """The VLANs a port with these lines has."""
    own, vlans, *_ = _port_parts(platform, block[1:])
    found = [re.search(r"\bvlan ([\d,-]+)$", line) for line in own + vlans]
    return {vid for m in found if m for vid in vlan_ids(m[1])}


def in_words(note):
    """A difference between the switch and NetBox for people to read."""
    switch, netbox = ("; ".join(note[side]) for side in ("switch", "netbox"))
    if note["on"] not in (switch, netbox):
        return f"{note['on']}: the switch has {switch or 'nothing'}, NetBox {netbox or 'nothing'}"
    if switch and netbox:
        return f"the switch has {switch}, NetBox {netbox}"
    return f"{note['on']}: only {'on the switch' if switch else 'in NetBox'}"


def _apart(now, new, old):
    """True when both changed something, each in its own way."""
    here, there, before = map(_words, (now, new, old))
    return here != there and here != before and there != before


def _only_describes(lines):
    return bool(lines) and all(line.startswith("description ") for line in lines)


def may_send(note):
    """Whether somebody may choose NetBox's value of a difference: where both changed it, and where the switch loses nothing by
    it, because it has no description or no name for the VLAN. What was changed only on the switch stays there."""
    alone = not note["switch"] and _only_describes(note["netbox"])
    unnamed = note["switch"] == [f"name VLAN{note['on'].removeprefix('vlan ').zfill(4)}"]
    return note["state"] == "both" or note["state"] == "switch" and (alone or unnamed)


def _agree(have, want, base, send=False):
    """The lines both agree on after one more look: NetBox's where the switch has the same, else what they agreed on before.
    Never compared before (`base` None): a value that differs counts as changed on the switch, a missing one as new in NetBox.
    `send`: somebody chose NetBox's (`may_send`)."""
    out = []
    for now, new, old in _slots(have, want, base or []):
        old = old if base is not None else now and new
        unnamed = now and now.startswith(" name ") and now.endswith(" ")  # `_names`
        alone = not now and _only_describes(_words(new)) or unnamed
        chosen = send and (_apart(now, new, old) or alone)
        agreed = new if _words(now) == _words(new) else now if chosen else old
        vids = [_vids(line) for line in (now, new, old)]
        if None not in vids:
            here, there, before = vids
            both = (here & there) | (before & (here ^ there))
            agreed = ALLOWED + vlan_list(both)
        out += [agreed] if agreed else []
    return out


def _agree_port(platform, have, want, base, names, template, send=False):
    """`_agree` for the lines of one port, and the name of the port template both agree on."""
    own, vlans, others, idle = _parts_of(platform, (have, want, base or []), 1, template)
    # The mode NetBox has no word for is what both have the same as long as NetBox says none.
    lines = idle[0] if not _mode(platform, want) and _mode(platform, have) == OTHER else []
    for part in (own, vlans):
        now, new, old = part
        if part is vlans and base is not None and len({_mode(platform, side) for side in part}) > 1:
            # As in `_merge_port`: with another mode the VLAN lines of a port are one value, and both agree on all of it or not.
            same = _words(now) == _words(new)
            lines = lines + (new if same else now if send and _apart(*part) else old)
        else:
            lines = lines + _agree(now, new, None if base is None else old, send)
    lines = _spoken(lines)
    now, new, old = others
    if names[0] is None or _words(now) == _words(new):
        return lines + new, names[0]
    if names[0] == names[1]:
        return lines + _agree(now, new, old, send), names[0]
    return lines + (now if send and names[1] and _apart(*others) else old), names[1]


COMPARED = "! what the switch and NetBox last had the same\n"  # so that a text with nothing else is not taken for no look at all


def settle(platform, standard, running_config, intended_config, agreed, send=()):
    """What NetBox and the switch agree on after a look at both, as configuration text; `agreed` is the text from the look
    before, "" at the first one. Then everything that differs counts as changed on the switch, so that nothing NetBox said
    until now is ever sent because of it.

    `send`: first lines of ports and VLANs where somebody chose NetBox's value (`may_send`)."""
    kept = [*standard.get("push", []), *standard.get("offer", [])]
    ports, were = templated(intended_config), templated(agreed)
    want = owned(intended_config, standard, kept, ports)
    have = _same_secrets(owned(running_config, standard, kept, ports), want)
    base = owned(agreed, standard, kept, were)
    out, found = [], _found(intended_config)
    for name in want:
        template = standard["blocks"][name].get("template")
        for now, new, old in _slots(*map(heads, (have[name], want[name], base[name])), line=_first):
            head = _first(new or now or old)
            if not now and head in found:
                continue
            names = ports.get(head), were.get(head)
            chosen = None  # its port template
            if not agreed or name == "interfaces" and _set_up(now, new, old):
                gets, chosen = new, names[0]
            elif now and new:
                inside = now[1:], new[1:], old and old[1:]
                if name == "interfaces":
                    lines, chosen = _agree_port(platform, *inside, names, template, head in send)
                elif _nested(*inside):
                    lines = new[1:] if _words(now[1:]) == _words(new[1:]) else (old or new)[1:]
                else:
                    if name == "vlans":
                        inside = _names(now), _names(new), old and _names(old)
                    lines = _spoken(_agree(*inside, head in send))
                gets = _agree(now[:1], new[:1], old and old[:1]) + _level(lines, *inside)
            elif name == "interfaces" and not new:
                gets = None  # a port NetBox gets again is new to it: what the switch has there stays
            else:
                # Only one side has it. That is a change of one of them, until both have it again or neither.
                gets, chosen = old if now or new else None, names[1]
                if head in send and _apart(now, new, old):
                    gets = now
            out += _kept(gets, chosen)
    return "".join([COMPARED, *out])


def _kept(block, template):
    """One block as the text of `settle` has it."""
    if not block:
        return []
    named = [f" {PORT_TEMPLATE}{template}"] if template else []
    return [_plain(line) + "\n" for line in [block[0], *named, *block[1:]]]


def taken_back(platform, standard, agreed, before, after):
    """`agreed` after NetBox went back to older values: `before` and `after` are what it rendered for a push. Where the two differ
    the older value counts as what both had the same, so nothing is sent because of it, and what the switch has is listed as
    made there. What waits for a push for another reason goes on waiting."""
    kept = [*standard.get("push", []), *standard.get("offer", [])]
    had, was, says = map(templated, (agreed, before, after))
    sides = owned(agreed, standard, kept, had), owned(after, standard, kept, says)
    target = merge(platform, standard, *sides, before, says, rule=BACK)["target"]
    changed = {head for head in was.keys() | says.keys() if was.get(head) != says.get(head)}
    names = had | {head: says.get(head) for head in changed}
    out = [COMPARED]
    for lines in target.values():
        for block in heads(lines):
            out += _kept(block, names.get(block[0]))
    return "".join(out)


def rendered_blocks(text, names):
    """{first line: that block as rendered, or None when there is none} for the first lines `names`."""
    found = {block[0]: "\n".join(block) for block in _split(text)}
    return {head: found.get(head) for head in names}


def accepted(platform, standard, agreed, blocks):
    """`agreed` once a branch is merged in which somebody accepted what a switch had. `blocks`: {first line: [what NetBox said about
    it before that, and after it]} (`rendered_blocks`). The difference is no order to the switch: when it has something else by now,
    that is a change made there. What NetBox got for the same port since then is none of this."""
    before, after = ("".join(f"{pair[i]}\n" for pair in blocks.values() if pair[i]) for i in (0, 1))
    return taken_back(platform, standard, agreed, before, after)


NO_TEMPLATE = "(none)"


def first_template(agreed, before, after, seen):
    """`agreed` with the lines each port had where NetBox gives it its first port template: they are what the template takes over.
    What somebody types there after that is a change on the switch. `seen`: {port: its lines a template is about}."""
    was, says, out = templated(before), templated(after), []
    for block in _split(agreed):
        head = block[0]
        out.append(head)
        port = head.removeprefix("interface ")
        if says.get(head) and not was.get(head) and port in seen and not templated("\n".join(block)):
            out += [f" {PORT_TEMPLATE}{NO_TEMPLATE}", *(f" {_plain(line)}" for line in seen[port])]
        out += block[1:]
    return "".join(line + "\n" for line in out)


def waits(standard, agreed, says):
    """First lines of the ports and VLANs NetBox says something else about than both last had the same."""
    one, two = (
        {
            block[0]: _words(block[1:])
            for lines in owned(side, standard, standard.get("push", []), templated(side)).values()
            for block in heads(lines)
        }
        for side in (agreed, says)
    )
    return {head for head in two if one.get(head) != two[head]}


def differing(standard, before, after):
    """First lines of the ports and VLANs that two rendered configurations say something else about."""
    one, two = (
        {
            block[0]: block
            for lines in owned(side, standard, standard.get("push", []), templated(side)).values()
            for block in heads(lines)
        }
        for side in (before, after)
    )
    return {head for head in one.keys() | two.keys() if one.get(head) != two.get(head)}


def render(changes):
    """Configuration text of `remediation()` output, the way an engineer would type it."""
    out = []
    for change in changes:
        parents = change["parents"]
        out += ["   " * depth + line for depth, line in enumerate(parents)]
        out += ["   " * len(parents) + line for line in change["lines"]]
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
            covered = zip(block[1:], _owns(block, children), strict=True)
            out += [(block[0], line) for line, mine in covered if not mine]
    return out


def highlight(running_config, standard, target, ports=()):
    """The whole running configuration as [(mark, line)]: `-` for a line a push would remove, `+` for one it would add,
    a space for all others. `target` is the text of the pushed blocks afterwards (`merge`), `ports` the ports with a port
    template. Lines no pushed block owns are never marked."""
    names = standard.get("push", [])
    now = {
        block[0]: (name, block[1:])
        for name, lines in owned(running_config, standard, names, ports).items()
        for block in heads(lines)
    }
    want = {
        block[0]: (name, block[1:])
        for name, lines in owned(target, standard, names, ports).items()
        for block in heads(lines)
    }

    def same(head):
        return head in want and _texts(now[head][1]) == _texts(want[head][1])

    rows, after, first_port = [], {}, None
    for block in _split(running_config):
        forms = [block] if _comment(block[0]) else _one_form(block)
        if first_port is None and block[0].startswith("interface "):
            first_port = len(rows)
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
    first = len(rows) if first_port is None else first_port
    for name in sorted(new, key=lambda name: after.get(name, first), reverse=True):
        place = after.get(name, first)
        rows[place:place] = new[name]
    return rows


def _texts(lines):
    return {line.strip() for line in lines}


def _marked(block, have, want):
    """One changed block: `have` and `want` are the lines a push owns in it, now and afterwards."""
    old, wanted = _texts(have), _texts(want)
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


def refuse_conflicts(notes, shown=5):
    """What was changed on the switch and in NetBox, each in its own way, is for a person to decide."""
    both = [in_words(note) for note in notes if note["state"] == "both"]
    if both:
        more = f"; and {len(both) - shown} more" if len(both) > shown else ""
        raise ValueError(
            f"changed on the switch and in NetBox since both were the same: {'; '.join(both[:shown])}{more}. Choose one in "
            "NetBox under NetOps > Changed on switches. Not listed there yet? Press Read now on the page of the switch first"
        )


OWN_PORT = re.compile(
    r"Management\d|(?:GigabitEthernet0/0|FastEthernet[01]|mgmt0)$"
)  # only for the management; no push changes it
VIRTUAL = re.compile(r"(?:Vlan|Loopback|Tunnel|Null)\d")


def _ports(running):
    """{interface: its lines} of a full configuration."""
    return {
        block[0].removeprefix("interface "): [line.strip() for line in block[1:]]
        for block in blocks(running)
        if block[0].startswith("interface ")
    }


def _ways(platform, ports, address, uplinks, ap_ports):
    """({port: the VLANs it has to keep} for every port the switch may be reached through, which of them are a guess, {port: its
    VLANs} that is less likely and not kept for that). `ports`: `_ports`. A cable in NetBox says that a port leads to another
    network device (`uplinks`) or to an access point (`ap_ports`). It never says that the other ports lead nowhere: most cables
    are not in NetBox."""
    # IOS prints IPv6 addresses in capitals, NetBox does not.
    own = re.compile(rf"ip(?:v6)? address {re.escape(address or '-')}(?:[ /]|$)", re.I)
    holder = next((name for name, lines in ports.items() if any(map(own.match, lines))), "")
    if OWN_PORT.match(holder):
        return {}, set(), {}
    routed = {
        name
        for name, lines in ports.items()
        if any(re.match(r"ip(?:v6)? address ", line) for line in lines)
    }
    svi = re.fullmatch(r"Vlan(\d+)", holder)
    needed = (
        {int(svi[1])} if svi else {int(name[4:]) for name in routed if re.fullmatch(r"Vlan\d+", name)}
    )
    sure, likely, maybe = {}, {}, {}
    for name, lines in ports.items():
        if OWN_PORT.match(name) or VIRTUAL.match(name) or name in ap_ports:
            continue
        lines = lines + _bundle(ports, lines)
        if "shutdown" in lines:
            continue
        if "no switchport" in lines or name in routed or any(n.startswith(f"{name}.") for n in routed):
            sure[name] = set()
            continue
        listed = next((vids for line in lines if (vids := _vids(line)) is not None), needed)
        mode = _mode(platform, lines)
        if mode == "trunk":
            if needed & listed:
                (sure if svi else maybe)[name] = needed & listed
            continue
        access = next(
            (m[1] for line in lines if (m := re.fullmatch(r"switchport access vlan (\d+)", line))), "1"
        )
        # A Catalyst port without a mode becomes a trunk as soon as the other side wants one.
        negotiates = mode == OTHER or platform == "ios" and "switchport mode access" not in lines
        if carried := needed & ({int(access)} | (listed if negotiates else set())):
            # Somebody made this one negotiate; the others are as they came.
            (likely if svi and mode == OTHER and needed & listed else maybe)[name] = carried
    known = sure | likely | maybe
    documented = {name: known.get(name) or set() for name in uplinks - ap_ports}
    # A documented cable may as well lead to a switch behind this one. Then the others are not kept for it, but named.
    guess, rest = {}, likely | maybe
    if address and not documented.keys() & known.keys():
        guess, rest = (likely, maybe) if sure or likely else (maybe, {})
    kept = documented | sure | guess
    return (
        kept,
        guess.keys() - documented.keys(),
        {name: rest[name] for name in rest.keys() - kept.keys()},
    )


def _bundle(ports, lines):
    """The lines of the port-channel a port with these lines belongs to: some switches write its VLANs only there."""
    group = next((m[1] for line in lines if (m := re.match(r"channel-group (\d+)", line))), None)
    return next((ports[name] for name in ports if name.lower() == f"port-channel{group}"), [])


def _stays_open(line, needed):
    """Whether a way into the switch still is one after this line. Everything not known to be harmless counts as harmful."""
    if re.match(r"(?:no )?description\b|no shutdown$", line) or line.startswith(
        "no " + ALLOWED.strip()
    ):
        return True  # without a list a trunk carries every VLAN
    vids = _vids(line)
    return vids is not None and needed <= vids


# Settings for a VLAN, if there is one: nobody is in a VLAN because of them. The rest of what names one counts as using it.
SETTINGS = re.compile(
    r"(?:no |default )?(?:spanning-tree|ip|ipv6|mac|mac-address-table|monitor|vtp|vlan (?!configuration )|errdisable"
    r"|device-tracking|logging|snmp-server|class-map|aaa|alias|banner|interface)\b"
)
PLAIN_VLAN = re.compile(r"(?:name |state |mtu |media |(?:no )?shutdown$)")  # in the VLAN itself
VLANS_IN = re.compile(
    r"\bvlans?(?:-list|-id|-aware-bundle \S+)? ([\d,-]+)|\bdot1q (?:vlan )?(\d+)"
    r"|\bprivate-vlan (?:host-association|association|mapping)(?: trunk)?(?: add)? ([\d, -]+)"
    r"|\bvlan (?:mapping|translation)(?: in| out| dot1q-tunnel)? ([\d, -]+)",
    re.I,
)


def _in_use(platform, running, before, after):
    """[(VLAN, what still uses it, why)] for everything in the full configuration that this push leaves as it is. `before`,
    `after`: {first line: block} of the ports a push owns, as they are and as they will be."""
    configured = blocks(running)
    called = {  # some lines name a VLAN by its name
        name.strip()[5:]: int(block[0].split()[1])
        for block in configured
        if re.fullmatch(r"vlan \d+", block[0])
        for name in _names(block)
        if name.strip().startswith("name ")
    }
    foreign, found = "which NetBox does not push", []
    for block in configured:
        head = block[0]
        if re.fullmatch(r"vlan \d+", head):
            special = [line.strip() for line in block[1:] if not PLAIN_VLAN.match(line.strip())]
            found += [(int(head[5:]), f"`{line}` in it", foreign) for line in special[:1]]
            for line in special:  # EOS: `private-vlan isolated primary vlan 100`
                if primary := re.search(r"\bprimary vlan (\d+)$", line):
                    found.append((int(primary[1]), f"`{head}`", foreign))
            continue
        if head.startswith("interface "):
            who, svi = head.removeprefix("interface "), re.fullmatch(r"interface Vlan(\d+)", head)
            found += [(int(svi[1]), who, foreign)] if svi else []
            own, vlans, *_ = _port_parts(platform, block[1:])
            pushed = {line.strip() for line in before.get(head, [])}
            lines = [line for line in map(str.strip, own + vlans) if line not in pushed]
            if "no switchport" in lines:
                lines = [line for line in lines if not line.startswith("switchport ")]
            lines = [line for line in lines if not SETTINGS.match(line) and not FREE_TEXT.match(line)]
        elif SETTINGS.match(head):
            continue
        else:
            who, lines = f"`{head}`", [line.strip() for line in block]
        for line in lines:
            listed = [vids for m in VLANS_IN.finditer(line) for vids in m.groups() if vids]
            used = {vid for vids in listed for vid in vlan_ids(re.sub(r"[ ,]+", ",", vids))}
            if named := re.fullmatch(r"(?:.* )?vlan (?:name )?\"?([^\"]+)\"?", line):
                used |= {called[named[1]]} if named[1] in called else set()
            found += [(vid, who, foreign) for vid in sorted(used)]
        for vid in sorted(_vlans_of(platform, after.get(head, []))):
            found.append((vid, who, "changed on the switch"))
    return found


def refuse_lockout(platform, running, changes, address, uplinks, ap_ports, have, target):
    """Refuse changes that could cut the switch off or strand a VLAN's users. `running` is the full configuration, `address`
    the one the switch is managed on, `have` and `target` the pushed blocks as they are and as they will be; `uplinks`,
    `ap_ports`: `_ways`. Returns the ports it changes although they could be the way as well."""
    ports = _ports(running)
    ways, guessed, rest = _ways(platform, ports, address, uplinks, ap_ports)
    problems, closed, doubtful = [], False, []
    for change in changes:
        name = change["parents"][0].removeprefix("interface ") if change["parents"] else None
        lines = change["lines"]
        if any("switchport " in line for line in lines) and any(
            s.startswith("channel-group ") for s in ports.get(name, [])
        ):
            problems.append(
                f"{name} belongs to a port-channel: its VLANs must be those of the port-channel, which NetBox does not push"
            )
        for line in lines if name in ways else ():
            if not _stays_open(line, ways[name]):
                problems.append(f"{name} may be the way to this switch, change it by hand: {line}")
                closed = closed or name in guessed
        if name in rest and not all(_stays_open(line, rest[name]) for line in lines):
            doubtful.append(name)
    if closed:
        problems.append(
            "nothing shows which port this switch is reached through, so each one that could be is kept: once the cable to the "
            "next network device is in NetBox, the others are free"
        )
    if gone := _vlans_removed(changes):
        ours = ({b[0]: b for b in heads(side.get("interfaces", []))} for side in (have, target))
        seen = set()
        for vid, name, why in _in_use(platform, running, *ours):
            if vid in gone and (vid, name) not in seen:
                seen.add((vid, name))
                problems.append(f"VLAN {vid} is still used by {name}, {why}: remove it there first")
    if problems:
        raise ValueError("; ".join(problems))
    return doubtful


def _vlans_removed(changes):
    return {
        int(m[1])
        for c in changes
        if not c["parents"]
        for s in c["lines"]
        if (m := re.fullmatch(r"no vlan (\d+)", s))
    }


def _to_know(running, target, changes, resend, doubtful, back=(), shown=5):
    """What the lines of a plan do not say by themselves. `back`: lines somebody took off the switch."""
    out = []
    if back:
        more = f" and {len(back) - shown} more" if len(back) > shown else ""
        out.append(
            f"somebody took this off the switch, and this puts it back: {'; '.join(back[:shown])}{more}"
        )
    if doubtful:
        more = f" and {len(doubtful) - shown} more" if len(doubtful) > shown else ""
        out.append(
            f"{', '.join(doubtful[:shown])}{more}: this switch could be reached through it as well, for NetBox has no cable there "
            "that says where it leads. If that is the way, the push cuts it, and the switch puts everything back after some minutes"
        )
    if gone := _vlans_removed(changes):
        # Such a trunk names no VLAN, so nothing refuses; whoever is behind it loses the VLAN all the same.
        after = _ports(running) | _ports(text(target))
        whole = [
            name
            for name, lines in after.items()
            if not any(line.startswith((ALLOWED, "no switchport", "ip address ")) for line in lines)
            and (
                "switchport mode trunk" in lines
                or any(line.startswith("switchport mode dynamic") for line in lines)
            )
        ]
        if whole:
            more = f" and {len(whole) - shown} more" if len(whole) > shown else ""
            out.append(
                f"VLAN {vlan_list(gone)} goes from this switch, so also for everybody behind the trunks without a list of "
                f"VLANs: {', '.join(whole[:shown])}{more}"
            )
    if resend and (names := secret_names(changes)):
        out.append(
            f"password {', '.join(names)}: sent again to every line above that has it, whatever password the switch has there "
            "now. Nobody can see whether somebody changed it by hand"
        )
    return out


ON_A_SERVER = re.compile(r"(?:tftp|ftp|scp|sftp|rcp|https?):", re.I)


def refuse_without_undo(platform, running):
    """IOS saves its configuration to the archive before a change and takes it from there to undo the change by itself."""
    if platform != "ios":
        return
    paths = [
        line.split(None, 1)[1]
        for block in blocks(running)
        if block[0] == "archive"
        for line in map(str.strip, block[1:])
        if line.startswith("path ")
    ]
    add = "add `archive`, ` path flash:netops-archive`, ` maximum 5` first"
    if not paths:
        raise ValueError(
            f"the switch could not undo a change that cuts it off, because it has no configuration archive: {add}"
        )
    if found := next((m for path in paths if (m := ON_A_SERVER.match(path))), None):
        raise ValueError(
            f"the switch could not undo a change that cuts it off, because its configuration archive is on a server "
            f"({found[0]}) it could not reach then; every push would also leave a copy with all passwords there: {add}"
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


def parse(platform, owned):
    """What a switch has, in NetBox's words: {vlans: {vid: name}, ports: {name: {description, enabled, mode, untagged, tagged}},
    dynamic: [port]} from owned blocks. dynamic: the switch negotiates the mode, or has another one NetBox has no word for, so
    here it has none."""
    vlans, ports, dynamic = {}, {}, []
    for block in heads(owned.get("vlans", [])):
        names = [line.strip() for line in _names(block)]
        vlans[int(block[0].split()[1])] = next(n for n in names if n.startswith("name "))[5:]
    for block in heads(owned.get("interfaces", [])):
        name, mode = block[0].split()[1], _mode(platform, block[1:])
        own, counting, *_ = _port_parts(platform, block[1:], left=True)
        own = [line.strip() for line in own]
        said = {
            m[1]: m[2] for line in counting if (m := re.match(r"switchport (.+) (\S+)$", line.strip()))
        }
        vlan = said.get("trunk native vlan" if mode == "trunk" else "access vlan")
        tagged = mode == "trunk" and "trunk allowed vlan" in said
        ports[name] = {
            "description": next(
                (line.split(None, 1)[1] for line in own if line.startswith("description ")), ""
            ),
            "enabled": "shutdown" not in own,
            "mode": {"access": "access", "trunk": "tagged" if tagged else "tagged-all"}.get(mode),
            # IOS prints `switchport mode access` alone for an access port in VLAN 1 (NetBox: no untagged VLAN).
            "untagged": int(vlan) if vlan else None,
            "tagged": vlan_ids(said["trunk allowed vlan"]) if tagged else [],
        }
        dynamic += [name] if mode == OTHER else []
    return {"vlans": vlans, "ports": ports, "dynamic": dynamic}


def _put_back(standard, names, before, running, changes):
    """Lines of chosen blocks both had, that somebody took off the switch, and that are sent again."""
    had, has = (
        {_plain(line).strip() for line in text(side).splitlines()} for side in (before, running)
    )
    chosen = [
        standard["blocks"][name]["owns"] for name in names if name not in standard.get("push", [])
    ]
    return [
        line
        for change in changes
        for line in map(masked, change["lines"])
        if _plain(line).strip() in had - has
        and any(re.match(owns, (change["parents"] or [line])[0]) for owns in chosen)
    ]


VTP = (
    "the switch is a VTP server or client, so its running-config does not list its VLANs and a push could not check them. For "
    "changes of VLANs set `vtp mode transparent` on it first"
)


def hides_vlans(platform, running_config):
    """True for a VTP server or client: its running-config does not list its VLANs."""
    return platform == "ios" and not re.search(
        r"^vtp mode (?:transparent|off)\s*$", running_config, re.M
    )


def compared(platform, standard, running_config):
    """The blocks a push sends without being asked, as far as this switch shows what it has of them."""
    hidden = {"vlans"} if hides_vlans(platform, running_config) else set()
    return [name for name in standard.get("push", []) if name not in hidden]


def compare(
    platform,
    standard,
    running_config,
    intended_config,
    agreed,
    names=(),
    resend=False,
    exact=False,
    scope=None,
):
    """`merge` from full configurations: the switch's running config, what NetBox renders, and `agreed` (`settle`).
    `names`: blocks, by default the standard's `push`. `resend`: count lines with a password that are there as missing."""
    names, ports = list(names or standard.get("push", [])), templated(intended_config)
    want = owned(intended_config, standard, names, ports)
    have = _same_secrets(owned(running_config, standard, names, ports), want, resend)
    result = merge(
        *(platform, standard, have, want, agreed, ports, exact, scope), found=_found(intended_config)
    )
    return result | {"have": have, "want": want, "ports": ports}


def accept(platform, standard, running_config, intended_config, agreed, accepted):
    """Somebody accepts what was changed on the switch in the ports and VLANs `accepted` (first lines): `was`, what NetBox says
    now, and `says`, what it has to say then, both like `parse` with the port's `lines` of port templates; `switch` likewise.
    What NetBox changed and nobody has pushed yet stays, unless the switch's change is about the same."""
    names, ports = list(standard["push"]), templated(intended_config)
    was = owned(intended_config, standard, names, ports)
    switch = _same_secrets(owned(running_config, standard, names, ports), was)
    says = merge(platform, standard, was, switch, agreed, ports, scope=accepted, rule=TAKE)["target"]
    # NetBox does not have the port at all: then it takes all of it.
    have = {block[0] for block in heads(was["interfaces"])}
    for block in heads(switch["interfaces"]):
        if block[0] in accepted and block[0] not in have:
            says["interfaces"] += block

    def values(side):
        found = parse(platform, side)
        lines = template_lines(text(side), standard)
        for name, port in found["ports"].items():
            port["lines"] = sorted(lines.get(name, ()))
        return found

    return {"was": values(was), "says": values(says), "switch": values(switch)}


def plan(
    platform,
    standard,
    running_config,
    intended_config,
    agreed,
    address=None,
    uplinks=(),
    ap_ports=(),
    names=(),
    resend=False,
    exact=False,
    scope=None,
):
    """Everything a push needs (`compare`, and what may never be sent): the owned text on both sides, the changes, and the
    rollback (the changes back). `names`: the blocks to push, by default the standard's `push`. `resend`: also the lines with
    a password that are there already. `uplinks`, `ap_ports`: `_ways`. `left`: what differs from NetBox and stays, in words;
    `know`: what the changes do not say by themselves; `waiting`: outside `scope`."""
    if cloudvision(platform, running_config):
        raise ValueError(CLOUDVISION)
    names = list(names or standard.get("push", []))
    if not names:
        raise ValueError(f"the {platform} standard pushes no blocks")
    allowed = [*standard.get("push", []), *standard.get("offer", [])]
    if refused := sorted(set(names) - set(allowed)):
        raise ValueError(
            f"the {platform} standard does not offer {', '.join(refused)} for pushing, only {', '.join(allowed)}"
        )
    hidden = "vlans" in names and hides_vlans(platform, running_config)
    if hidden:
        names.remove("vlans")
    if not names:
        raise ValueError(VTP)
    refuse_without_undo(platform, running_config)
    if not agreed:
        raise ValueError(
            "NetBox has not compared this switch with its data yet, so nobody knows what was changed on it by hand: wait for "
            "the job `Changes made on switches` (NetBox > Operations > Jobs)"
        )
    found = compare(
        *(platform, standard, running_config, intended_config, agreed),
        *(names, resend, exact, scope),
    )
    running, intended, target = found["have"], found["want"], found["target"]
    refuse_conflicts(found["notes"])
    changes = remediation(platform, text(running), text(target))
    if hidden and any(
        re.search(r"\bvlan (?:add )?(?!1$)[\d,-]+$", line) and not line.startswith("no ")
        for change in changes
        for line in change["lines"]
        if not FREE_TEXT.match(line)
    ):
        raise ValueError(VTP)
    _refuse_secret_in_text(
        [*text(intended).splitlines(), *(line for c in changes for line in c["lines"])]
    )
    doubtful = refuse_lockout(
        *(platform, running_config, changes, address, set(uplinks), set(ap_ports), running, target)
    )
    refuse_unready(running_config, changes)
    there = (
        _same_secrets(owned(running_config, standard, names, found["ports"]), intended)
        if resend
        else running
    )
    back = remediation(platform, text(target), text(there))
    for change in back:
        change["lines"] = [masked(line) for line in change["lines"]]
    return {
        "blocks": names,
        "running": text(running),
        "intended": text(intended),
        "changes": _short_lists(changes, text(running)),
        "rollback": _short_lists(back, text(target)),
        "left": [in_words(note) for note in found["notes"] if note["state"] == "switch"],
        "know": _to_know(
            *(running_config, target, changes, resend, doubtful),
            _put_back(
                standard, names, owned(agreed, standard, names, templated(agreed)), there, changes
            ),
        )
        + ([f"no VLAN is compared or sent: {VTP}"] if hidden else []),
        "waiting": found["waiting"],
    }
