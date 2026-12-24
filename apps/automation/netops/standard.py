"""The configuration standard as files (standards/): what applies to a device, what it renders, how switches compare.

    platforms/PLATFORM.yml                  the blocks of a platform and which running-config lines each one owns
    configlets/PLATFORM/BLOCK.j2            the lines of one block
    configlets/PLATFORM/BLOCK.MODEL.j2      the same for one model: C9300-48P uses BLOCK.c9300-48p.j2, else BLOCK.c9300.j2
    contexts/global.yml, site-SITE.yml, role-ROLE.yml   the values, from general to specific

The names decide; nothing lists the files. standards/root.j2 follows the same rules in NetBox, which has the final word.
Here they are applied to files, so that a change can be tried on every switch before it is merged.
"""

import re
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import yaml
from jinja2 import FileSystemLoader
from jinja2.sandbox import SandboxedEnvironment

from . import Refused, sections

# File name prefix -> (what NetBox assigns the config context to, weight: the heavier one wins).
KINDS = {"site": ("sites", 3000), "role": ("roles", 3500)}
NAME = re.compile(r"[a-z][a-z0-9_]{0,30}")
TOPICS = 40  # of what no template covers
SHOWN = 12  # differing lines per block


def contexts(root):
    """[{name, file, weight, sites|roles|platforms: [slug]}] for every file with values, the lightest first."""
    found = []
    for path in sorted((Path(root) / "standards/platforms").glob("*.yml")):
        found.append((f"platform {path.stem}", path, 2000, {"platforms": [path.stem]}))
    for path in sorted((Path(root) / "standards/contexts").glob("*.yml")):
        kind, _, slug = path.stem.partition("-")
        if path.stem == "global":
            found.append(("global", path, 1000, {}))
        elif kind in KINDS and slug:
            assign, weight = KINDS[kind]
            found.append((f"{kind} {slug}", path, weight, {assign: [slug]}))
        else:
            raise ValueError(f"{path.name}: name it global.yml, site-SITE.yml or role-ROLE.yml")
    return [
        {"name": f"Standard - {name}", "file": path.relative_to(root).as_posix(), "weight": weight}
        | where
        for name, path, weight, where in sorted(found, key=lambda item: item[2])
    ]


def merge(base, overlay):
    """NetBox's rule for config contexts: mappings merge, everything else is replaced."""
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = value
    return base


def values(root, platform, site, role=None):
    here, merged = {"platforms": platform, "sites": site, "roles": role}, {}
    for entry in contexts(root):
        if all(here[key] in entry[key] for key in here if key in entry):
            merge(
                merged, yaml.safe_load((Path(root) / entry["file"]).read_text(encoding="utf-8")) or {}
            )
    return merged


def render(root, device, context):
    """The lines NetBox would render. `device`: an object with the attributes the configlets use."""
    env = SandboxedEnvironment(loader=FileSystemLoader(str(root)))
    env.filters |= {"vlan_list": sections.vlan_list, "site_vlans": sections.site_vlans}
    return env.get_template("standards/root.j2").render(device=device, **context)


def record(name, platform, site, role, model, **more):
    """The part of a NetBox device the compared blocks may use."""
    return SimpleNamespace(
        name=name,
        platform=SimpleNamespace(slug=platform),
        site=SimpleNamespace(slug=site, name=site),
        role=SimpleNamespace(slug=role),
        device_type=SimpleNamespace(part_number=model, model=model),
        **more,
    )


def compare(root, devices, configs, facts):
    """How every switch meets the standard in `root`. Blocks NetBox pushes are left out: Branch preview shows those."""
    blocks = defaultdict(lambda: {"same": 0, "different": 0, "lines": defaultdict(list)})
    result = {"switches": 0, "in_standard": 0, "not_read_yet": []}
    lines, topics = {}, defaultdict(lambda: defaultdict(int))
    for device in devices:
        if not (Path(root) / f"standards/platforms/{device.platform}.yml").is_file():
            continue
        if device.name not in configs or device.name not in facts:
            result["not_read_yet"].append(device.name)
            continue
        context = values(root, device.platform, device.site, device.role)
        standard = context["standard"]
        names = [name for name in standard["order"] if name not in standard.get("push", [])]
        have = sections.owned(configs[device.name], standard, names)
        target = record(
            device.name, device.platform, device.site, device.role, facts[device.name]["model"]
        )
        equal = True
        for name in names:
            only = context | {"standard": standard | {"order": [name]}}
            want = render(root, target, only).splitlines()
            block = blocks[f"{device.platform}/{name}"]
            if want == have[name]:
                block["same"] += 1
                continue
            equal, block["different"] = False, block["different"] + 1
            found = [f"missing: {line.strip()}" for line in want if line not in have[name]]
            found += [f"not in the standard: {line.strip()}" for line in have[name] if line not in want]
            for line in found or ["the same lines in another order"]:
                block["lines"][line].append(device.name)
        result["switches"] += 1
        result["in_standard"] += equal
        left = sections.uncovered(configs[device.name], standard)
        total = lines.setdefault(device.platform, [0, 0])
        total[0] += sum(map(len, sections.blocks(configs[device.name])))
        total[1] += len(left)
        for topic in {_topic(*line) for line in left}:
            topics[device.platform, topic][device.name] = sum(_topic(*line) == topic for line in left)
    for block in blocks.values():
        most = sorted(block["lines"].items(), key=lambda item: (-len(item[1]), item[0]))[:SHOWN]
        block["lines"] = {
            line: names if len(names) <= 5 else [*names[:5], f"and {len(names) - 5} more"]
            for line, names in most
        }
    most = sorted(topics.items(), key=lambda item: (-len(item[1]), -sum(item[1].values()), item[0]))
    return result | {
        "blocks": dict(sorted(blocks.items())),
        "covered": {
            name: 100 * (all_ - left) // all_ for name, (all_, left) in sorted(lines.items()) if all_
        },
        "not_covered": [
            {
                "platform": platform,
                "starts": topic,
                "switches": len(found),
                "lines": sum(found.values()),
            }
            for (platform, topic), found in most[:TOPICS]
        ],
    }


def _topic(head, line):
    """What a line without a template is about, short enough to count over many switches: `spanning-tree mode`, `line vty`,
    `(port) authentication`."""
    if head.startswith("interface "):
        kind = "port" if re.search(r"Ethernet|GigE", head) else re.split(r"\d", head.split()[1])[0]
        words = line.split()
        return (
            f"({kind}) {' '.join(words[:2] if words[0] in ('no', 'ip', 'switchport') else words[:1])}"
        )
    return " ".join(word for word in head.split()[:2] if not re.match(r"[\d<]", word))


def draft(root, platform, name, starts, config, absent=False):
    """{path: text} that adds block `name`: the lines of `config` that start with `starts`, or, with `absent`, the rule
    that no switch may have such lines."""
    path = Path(root) / f"standards/platforms/{platform}.yml"
    if not path.is_file():
        raise Refused(f"there is no standard for platform {platform}")
    if not NAME.fullmatch(name):
        raise Refused("name the block with small letters, digits and _, for example ntp or no_http")
    text = path.read_text(encoding="utf-8")
    before = yaml.safe_load(text)
    standard = before["standard"]
    if name in standard["blocks"]:
        raise Refused(f"the standard already has a block {name}: change its configlet instead")
    owns = f"^{re.escape(starts).replace(chr(92) + ' ', ' ').replace(chr(92) + '-', '-')}(?: |$)"
    chosen = [block for block in sections.blocks(config) if re.match(owns, block[0])]
    for block in chosen:
        for other in standard["order"]:
            if re.match(standard["blocks"][other]["owns"], block[0]):
                raise Refused(f"'{block[0]}' already belongs to the block {other}")
    after = {
        "standard": standard
        | {"order": [*standard["order"], name]}
        | {"blocks": standard["blocks"] | {name: {"owns": owns}}}
    }
    if absent:
        body = f"{{# No switch may have lines that start with: {starts} #}}\n"
    else:
        lines = sections.owned(config, after["standard"], [name])[name]
        if not lines:
            raise Refused(f"this switch has no line that starts with '{starts}'")
        if any("<" in line and "hidden>" in line for line in lines):
            raise Refused("a line holds a password, which does not belong in the standard")
        body = "\n".join(lines) + "\n"
        if re.search(r"\{[{%#]", body):
            body = "{% raw %}\n" + body + "{% endraw %}\n"
    quoted = owns.replace("'", "''")
    new = re.sub(r"(?m)^(  order: \[.*)\]$", rf"\g<1>, {name}]", text, count=1)
    # After the last block, whatever follows the blocks.
    new = re.sub(
        r"(?m)^(  blocks:\n(?:(?:    .*)?\n)*)",
        lambda found: found[1].rstrip("\n") + f"\n    {name}: {{owns: '{quoted}'}}\n",
        new,
        count=1,
    )
    if yaml.safe_load(new) != after:
        raise Refused(f"{path.name} is laid out differently than expected; add the block by hand")
    return {
        path.relative_to(root).as_posix(): new,
        f"standards/configlets/{platform}/{name}.j2": body,
    }
