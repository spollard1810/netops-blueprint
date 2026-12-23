"""Configuration sections: which lines a standard block owns, and the exact lines that make a switch match NetBox.

One implementation for three readers, so they always agree:
  * netops.observed   standard/<device>.cfg in the observed-state repository (what netbox-config-diff compares)
  * netops.intent     the push job: plan, apply and read-back (automation/write/intent.yml)
  * NetBox            the branch preview script (deploy/compose/netbox: the image copies this file into the
                      netops_netbox plugin), so a preview shows the same lines a push would send

A platform standard (standards/platforms/<platform>.yml) names its blocks; per block:
  owns      regex for the first line of every running-config block it owns
  children  optional regex: only child lines matching it are owned (the rest of the block is left alone)
`push` lists the blocks NetBox pushes. Every other block is compared but never sent.

Needs only the standard library and hier_config 2.3.1 (the version netbox-config-diff installs in NetBox).
"""

import copy
import re

# hier_config's name for each netops platform that has a standard.
HIER_OS = {"eos": "eos", "ios": "ios"}

# A new value replaces the old one on these platforms; without these rules hier_config would first negate the old
# line (`no switchport trunk allowed vlan 10,20` briefly allows every VLAN on the trunk).
IDEMPOTENT = [
    {"lineage": [{"startswith": "interface"}, {"startswith": prefix}]}
    for prefix in (
        "description ",
        "switchport mode ",
        "switchport access vlan ",
        "switchport trunk allowed vlan ",
        "switchport trunk native vlan ",
    )
] + [{"lineage": [{"startswith": "vlan "}, {"startswith": "name "}]}]
# Remove a description without repeating its old text.
NEGATE_WITH = [
    {"lineage": [{"startswith": "interface"}, {"startswith": "description "}], "use": "no description"}
]


def blocks(text):
    """Top-level blocks of an IOS-style configuration: [first line, indented children...]. Comment lines (`!`)
    and `end` are dropped; a banner keeps its body up to its terminator (EOF, or the delimiter character).
    Lines the switch groups or splits only for printing are put into one form (`_one_form`)."""
    lines, out, index = text.splitlines(), [], 0
    while index < len(lines):
        line = lines[index].rstrip()
        index += 1
        if not line.strip() or line.startswith("!") or line == "end":
            continue
        if line[0].isspace() and out:
            out[-1].append(line)
            continue
        block = [line]
        end = _banner_end(line) if line.startswith("banner ") else None
        while end is not None and index < len(lines):
            body = lines[index].rstrip()
            index += 1
            block.append(body)
            if (body.strip() == "EOF") if end == "EOF" else (end in body):
                break
        out.append(block)
    return [form for block in out for form in _one_form(block)]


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


def owned(text, standard, names=None):
    """{block name: [lines]} of the blocks in `names` (default: every block), in the standard's block order.
    A running-config block belongs to the first block in `order` whose `owns` matches its first line; with
    `children` only matching child lines are kept. `ignore` patterns are removed from every kept line."""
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
                kept = [line for line in block[1:] if children is None or re.match(children, line)]
                found[name].extend([block[0], *kept])
            break
    for name, lines in found.items():
        for pattern in standard.get("ignore", []):
            lines = [re.sub(pattern, "", line).rstrip() for line in lines]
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


def text(sections):
    """The lines of `owned()` as configuration text."""
    return "".join(line + "\n" for lines in sections.values() for line in lines)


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
            nested.append({"parents": [child.text], "lines": [c.text for c in child.children]})
        else:
            (last if child.text.startswith("no ") else first).append(child.text)
    out = [{"parents": [], "lines": first}] if first else []
    out += nested
    out += [{"parents": [], "lines": last}] if last else []
    return out


def render(changes):
    """Configuration text of `remediation()` output, the way an engineer would type it."""
    out = []
    for change in changes:
        indent = " " * (3 * len(change["parents"]))
        out += change["parents"] + [indent + line for line in change["lines"]]
    return "".join(line + "\n" for line in out)


def refuse_unmatched(platform, standard, running, intended):
    """A block a push owns must exist on both sides: NetBox never adds or removes a physical interface, and a
    switch block missing from NetBox is a data gap to fix in NetBox, not a line to negate on the switch."""
    problems = []
    for name in standard.get("push", []):
        if name == "vlans":
            continue
        have = {lines[0] for lines in heads(running.get(name, []))}
        want = {lines[0] for lines in heads(intended.get(name, []))}
        if have - want:
            problems.append(f"{name}: on the switch, not in NetBox: {', '.join(sorted(have - want))}")
        if want - have:
            problems.append(f"{name}: in NetBox, not on the switch: {', '.join(sorted(want - have))}")
    if problems:
        raise ValueError("; ".join(problems))


def heads(lines):
    """Group owned lines into [first line, children...] blocks."""
    out = []
    for line in lines:
        if line[:1].isspace() and out:
            out[-1].append(line)
        else:
            out.append([line])
    return out


def plan(platform, standard, running_config, intended_config):
    """Everything a push needs, from two full configurations (the switch's running config and what NetBox
    renders): the owned text on both sides, the changes, and the rollback (the changes back)."""
    names = standard.get("push", [])
    if not names:
        raise ValueError(f"the {platform} standard pushes no blocks")
    if (
        platform == "ios"
        and "vlans" in names
        and not re.search(r"^vtp mode (?:transparent|off)\s*$", running_config, re.M)
    ):
        raise ValueError(
            "the switch is a VTP server or client, so its running-config does not list its VLANs and a push "
            "could not check them: set `vtp mode transparent` first"
        )
    running = owned(running_config, standard, names)
    intended = owned(intended_config, standard, names)
    refuse_unmatched(platform, standard, running, intended)
    changes = remediation(platform, text(running), text(intended))
    return {
        "blocks": names,
        "running": text(running),
        "intended": text(intended),
        "changes": changes,
        "rollback": remediation(platform, text(intended), text(running)),
    }
