"""The configuration standard as files (standards/): what applies to a device, what it renders, how switches compare.

    platforms/PLATFORM.yml                  the blocks of a platform and which running-config lines each one owns
    configlets/PLATFORM/BLOCK.j2            the lines of one block
    configlets/PLATFORM/BLOCK.MODEL.j2      the same for one model: C9300-48P uses BLOCK.c9300-48p.j2, else BLOCK.c9300.j2
    contexts/                               the values, and schema.yml, which says what they look like (netops_inventory.contexts)

The names decide; nothing lists the files. standards/root.j2 follows the same rules in NetBox, which has the final word.
Here they are applied to files, so that a change can be tried on every switch before it is merged.
"""

import re
from collections import defaultdict
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import yaml
from jinja2 import FileSystemLoader
from jinja2.sandbox import SandboxedEnvironment

from netops_inventory import contexts
from netops_inventory.onboard import slug

from . import Refused, catalog, sections

# The platforms NetBox can compare, and how netbox-config-diff calls each one (tools/standards.py tells it).
DRIVERS = {"eos": "arista_eos", "ios": "cisco_iosxe", "nxos": "cisco_nxos"}
# What the first template of a platform is added to.
EMPTY = """# {0}: NetBox config context "Standard - platform {0}" (assigned to NetBox platform {0}).
# Same keys as standards/platforms/eos.yml. This platform is only compared: a push has no rules for it (netops/sections.py).
standard:
  order: []
  push: []
  blocks: {{}}
"""
NAME = re.compile(r"[a-z][a-z0-9_]{0,30}")
TOPICS = 40  # of what no template covers
SHOWN = 12  # differing lines per block


def values(root, platform, site, role=None, model=None):
    """What the files give for one device; everything by its short name in NetBox."""
    return contexts.Contexts(root).merged(platform, site, role, model).values


def device_type(library, device):
    """The short name of the device's model in NetBox, as netops.hardware makes it."""
    found = catalog.exact(library, device.platform, device.model)
    return found["slug"] if found else slug(f"{catalog.vendor(device.platform)} {device.model}")


def explain(root, device, library):
    """The values of one switch, each with the file and line it comes from and what it replaced there."""
    files = contexts.Contexts(root)
    merged = files.merged(device.platform, device.site, device.role, device_type(library, device))
    return {"switch": device.name, "values": contexts.explain(merged), "note": merged.note}


def render(root, device, context):
    """The lines NetBox would render. `device`: an object with the attributes the configlets use."""
    env = SandboxedEnvironment(loader=FileSystemLoader(str(root)))
    env.filters |= sections.FILTERS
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


def compare(root, devices, configs, facts, library=Path("catalog")):
    """How every switch meets the standard in `root`. Blocks NetBox pushes are left out: Branch preview shows those."""
    files = contexts.Contexts(root)
    merged = cache(files.merged)
    blocks = defaultdict(lambda: {"same": 0, "different": 0, "lines": defaultdict(list)})
    result = {"switches": 0, "in_standard": 0, "not_read_yet": [], "note": files.flat}
    lines, topics = {}, defaultdict(lambda: defaultdict(int))
    for device in devices:
        if not (Path(root) / f"standards/platforms/{device.platform}.yml").is_file():
            continue
        if device.name not in configs or device.name not in facts:
            result["not_read_yet"].append(device.name)
            continue
        model = device_type(library, device)
        context = merged(device.platform, device.site, device.role, model).values
        standard = context["standard"]
        names = [name for name in standard["order"] if name not in standard.get("push", [])]
        config = sections.spelled(configs[device.name], device.name)
        have = sections.owned(config, standard, names)
        target = record(
            device.name, device.platform, device.site, device.role, facts[device.name]["model"]
        )
        equal = True
        for name in names:
            only = context | {"standard": standard | {"order": [name]}}
            want = sections.comparable(render(root, target, only))
            has = sections.comparable(sections.text({name: have[name]}))
            block = blocks[f"{device.platform}/{name}"]
            if want == has:
                block["same"] += 1
                continue
            equal, block["different"] = False, block["different"] + 1
            found = [f"missing: {line.strip()}" for line in want if line not in has]
            found += [f"not in the standard: {line.strip()}" for line in has if line not in want]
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
    that no switch may have such lines. The first block of a platform brings the file of the platform with it."""
    path = Path(root) / f"standards/platforms/{platform}.yml"
    if platform not in DRIVERS:
        raise Refused(f"NetBox can compare only {', '.join(DRIVERS)}, not {platform}")
    if not NAME.fullmatch(name):
        raise Refused("name the block with small letters, digits and _, for example ntp or no_http")
    text = path.read_text(encoding="utf-8") if path.is_file() else EMPTY.format(platform)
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
        # Somebody with one switch could write a template that puts a stored password on all of them.
        if sections.SECRET.search(body) or re.search(r"\{%[-+]?\s*endraw", body):
            raise Refused("a line looks like a part of a template: add this block by hand")
        if re.search(r"\{[{%#]", body):
            body = "{% raw %}\n" + body + "{% endraw %}\n"
    quoted = owns.replace("'", "''")
    new = re.sub(
        r"(?m)^  order: \[(.*)\]$",
        lambda found: f"  order: [{', '.join(filter(None, (found[1], name)))}]",
        text,
        count=1,
    )
    new = re.sub(r"(?m)^  blocks: \{\}$", "  blocks:", new, count=1)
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
