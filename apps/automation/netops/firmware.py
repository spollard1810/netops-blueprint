"""New firmware for switches in two steps (docs/firmware.md): `copy` puts the checked image on the switch and changes nothing
else; `install` starts the switch with it. automation/write/_firmware.yml does the work; this decides and checks.

A Catalyst 9000 in install mode undoes an installation by itself unless the job confirms it after the restart. An Arista or an
older Catalyst does not: there a person needs a way to the console.

What a switch starts from is in its `boot system` lines. The plan shows each line that goes or comes. The new image gets the first
place and what was there stays behind it, except on an Arista, which names only one image.
"""

import re
from hashlib import file_digest
from pathlib import Path

from netops_inventory import firmware

from . import Refused, intent

STORE = Path("/srv/firmware")  # state/firmware on the server
STEPS = ("copy", "install")
ROOM = 1.1  # an image needs its size and some more; `install add` unpacks it once again
UNDO_MINUTES = 60
BOOT = re.compile(r"^(?:! )?(boot system .*?)\s*$", re.M)  # EOS shows its line as a comment
# These keep all images in one line, with `;` between them: a second line would replace the first. Others have a line for each.
ONE_LINE = re.compile(r"(?:WS-)?C(?:2960|3560|3750)", re.I)
MEMBER = re.compile(
    r"^\*?\s*\d+\s+\d+\s+(?:WS-)?C\S+\s+\S+\s+\S+", re.M
)  # one switch of a stack in `show version`


def report(devices, facts, rules):
    """How the switches compare with inventory/firmware.yml."""
    result = {"as_wanted": 0, "other_version": [], "newer": [], "no_rule": {}, "not_read_yet": []}
    for device in devices:
        if device.platform not in ("eos", "ios"):
            continue
        said = facts.get(device.name)
        if not said:
            result["not_read_yet"].append(device.name)
            continue
        rule = firmware.wanted(rules, said["model"])
        if rule is None:
            result["no_rule"][said["model"]] = result["no_rule"].get(said["model"], 0) + 1
        elif firmware.same(rule["version"], said["firmware"]):
            result["as_wanted"] += 1
        else:
            newer = firmware.newer(said["firmware"], rule["version"]) and not rule.get("older")
            result["newer" if newer else "other_version"].append(
                {
                    "device": device.name,
                    "model": said["model"],
                    "has": said["firmware"],
                    "wanted": rule["version"],
                }
            )
    return result


def stored(rule, store=STORE):
    """Size of the image on the server, after checking that it is the right one."""
    path = Path(store, rule["file"])
    if not path.is_file():
        raise Refused(f"{rule['file']} is not in state/firmware on the server")
    with path.open("rb") as image:
        if file_digest(image, "sha512").hexdigest() != rule["sha512"].lower():
            raise Refused(
                f"{rule['file']} is damaged or another file: its SHA-512 is not the one in firmware.yml"
            )
    return path.stat().st_size


def on_flash(listing, name):
    """(size of the file there or None, free bytes) from `dir flash:`."""
    free = re.search(r"\((\d+) bytes free\)", listing)
    if not free:
        raise Refused("the switch does not list its flash")
    # Arista: `-rw-  1234  Mar 26 2020  NAME`; Catalyst has a file number before it.
    size = re.search(rf"^\s*(?:\d+\s+)?[-rwxd]{{4}}\s+(\d+)\s.*\s{re.escape(name)}\s*$", listing, re.M)
    return int(size[1]) if size else None, int(free[1])


def starts(config):
    """The `boot system` lines of a running configuration, each path written one way."""
    return [line.replace("flash:/", "flash:") for line in BOOT.findall(config)]


def boot(platform, model, have, image):
    """(commands that put `image` first, the lines the switch must then show, commands that bring back the lines `have`)"""
    new = f"flash:{image}"
    if platform == "eos":
        return [f"boot system {new}"], [f"boot system {new}"], have
    # Some models, by what their users report the 2960 too, keep the line outside the configuration. A new one would replace it,
    # nobody would have seen it, and the job could not bring it back.
    if not have:
        raise Refused(
            "its configuration shows no `boot system` line, so nobody can see here what it starts from: look at `show boot`. "
            "Type the line for the image it runs now, save and plan again; if the configuration still shows none, do this step by hand"
        )
    if ONE_LINE.match(model):
        if len(have) > 1:
            raise Refused("it has `boot system` lines for several switches: change them by hand")
        which, paths = re.fullmatch(r"boot system ((?:switch \S+ )?)(.*)", have[0]).groups()
        line = f"boot system {which}{';'.join([new, *(p for p in paths.split(';') if p and p != new)])}"
        return [line], [line], have
    after = [f"boot system {new}", *(line for line in have if line.split()[-1] != new)]
    # A new line goes to the end, so all of them are typed again.
    return ["no boot system", *after], after, ["no boot system", *have]


def plan(platform, facts, config, info, listing, rules, step, *, verify=False, store=STORE):
    rule = firmware.wanted(rules, facts.model)
    if rule is None:
        raise Refused(f"no firmware is chosen for {facts.model} in inventory/firmware.yml")
    there, free = on_flash(listing, rule["file"])
    current = firmware.same(rule["version"], facts.version)
    size = there if verify else stored(rule, store)
    done = current or (step == "copy" and there == size and size is not None)
    if done:
        return _result(facts, rule, step, [], {})
    if verify:
        what = f"it runs {facts.version}" if step == "install" else "the image is not on its flash"
        return _result(facts, rule, step, [what], {})
    if firmware.newer(facts.version, rule["version"]) and not rule.get("older"):
        raise Refused(
            f"it runs {facts.version}, which is newer than {rule['version']} in inventory/firmware.yml. Somebody may have wanted that: "
            f"choose {facts.version} there, or write `older: true` into the rule to go back"
        )
    installs = platform == "ios" and re.search(
        r"^\*?\s*\d+\s+\d+\s+\S+\s+\S+\s+\S+\s+INSTALL\s*$", info, re.M
    )
    if platform == "ios" and "Cisco IOS XE Software" in info and not installs:
        raise Refused("it runs in bundle mode (show version): convert it to install mode by hand first")
    how = "eos" if platform == "eos" else "install" if installs else "boot"
    if how == "boot" and len(MEMBER.findall(info)) > 1:
        raise Refused(
            "it is a stack, and each switch in it needs the image on its own flash: do it by hand"
        )
    copy = there != size
    if copy and platform == "ios" and not re.search(r"^ip scp server enable$", config, re.M):
        raise Refused("the image comes over SCP: the switch needs `ip scp server enable`")
    if copy and free < size * ROOM:
        raise Refused(
            f"{free // 10**6} MB are free on flash, the image has {size // 10**6} MB: remove old images"
        )
    lines = [f"copy {rule['file']} ({size // 10**6} MB) to flash and check it"] if copy else []
    have = starts(config)
    send, after, back = [], have, []
    if step == "install" and how != "install":
        send, after, back = boot(platform, facts.model, have, rule["file"])
        send, back = ([], []) if after == have else (send, back)
        if platform == "eos" and send:
            lines += [f"no {line}" for line in have]  # its new line takes the place of the old one
        lines += send
    if step == "install":
        undo = (
            f"the switch goes back to {facts.version} by itself unless the job confirms within {UNDO_MINUTES} minutes"
            if how == "install"
            else "this switch cannot go back by itself: have a way to its console"
        )
        lines += [
            f"restart from {facts.version} to {rule['version']}: nobody behind it is connected meanwhile",
            undo,
        ]
    work = {
        "bring": copy,
        "file": rule["file"],
        "sha512": rule["sha512"].lower(),
        "mode": how,
        "undo": UNDO_MINUTES,
        "boot": send,
        "started": have,
        "starts": after,
        "back": back,
    }
    return _result(facts, rule, step, lines, work, back)


def _result(facts, rule, step, lines, work, back=()):
    return {
        "blocks": ["firmware", step],
        "running": facts.version,
        "intended": rule["version"] + rule["sha512"],
        "changes": [{"parents": [], "lines": lines}] if lines else [],
        "send": "".join(line + "\n" for line in lines),
        "rollback": [{"parents": [], "lines": [*back]}] if back else [],
        # No configuration lines of a push: the playbook looks at the boot lines itself (`started`, `starts`).
        "write": {"how": "_firmware.yml", "step": step, "version": rule["version"], "changes": []}
        | {"apart": ["boot system "]}
        | work,
    }


def push(device, raw, step, approval=None, *, verify=False, rules=None):
    if device.platform not in ("eos", "ios"):
        raise Refused("firmware goes only to Arista and Catalyst switches")
    if raw is None:
        found = intent.gate(device, None, None, None)
        found["target"]["observe"]["hardware"] = "dir flash:"
        return found

    def work(facts, config):
        chosen = firmware.rules() if rules is None else rules
        return plan(
            device.platform, facts, config, raw["info"], raw["hardware"], chosen, step, verify=verify
        )

    return intent.gate(device, raw, approval, work, verify=verify)
