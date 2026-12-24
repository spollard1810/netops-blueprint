"""Push NetBox intent: make a switch's NetBox-owned sections (standards/platforms/<platform>.yml `push`), or the blocks
of the standard somebody chose (`offer`), match what NetBox renders. The device is only ever touched by
automation/write/intent.yml.

Like every writer gate (netops.change), this runs twice per job and never opens a device session:
`--emit-vars` names the target; `--emit-vars --observed -` takes the state the playbook captured, renders the
device in NetBox (main, i.e. merged branches only), and prints the exact changes plus a digest of everything
they depend on. Apply needs that digest: if the switch, NetBox's data or the changes moved since the plan, the
digest differs and the push refuses. After the write, `--verify` requires that nothing is left to change.
"""

import json
import os
import re
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

import yaml

from . import Refused, backup, change, observed, sections

# A changed line goes to the switch CLI as typed: printable ASCII only, and no `?` (the CLI's help key).
SAFE_LINE = re.compile(r"[\x20-\x3e\x40-\x7e]{1,240}")


def standard(platform):
    """The platform standard (the same file NetBox has as config context and Oxidized reads)."""
    root = Path(os.environ.get("NETOPS_STANDARDS_DIR", "standards"))
    path = root / "platforms" / f"{platform}.yml"
    if not path.is_file():
        raise Refused(f"no configuration standard for platform {platform}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))["standard"]


def rendered(device, facts):
    """What NetBox renders for the device (config template "Configuration standard", main branch)."""
    from .netbox import NetBox

    api = NetBox()
    found = api.one("dcim/devices", name=device.name)
    if found is None:
        raise Refused(f"{device.name} is not in NetBox")
    if (found.get("serial") or "") != facts.serial:
        raise Refused(
            f"NetBox has serial {found.get('serial') or '(none)'} for {device.name}, the switch reports "
            f"{facts.serial}: sync the device first"
        )
    if sections.MANAGED not in {tag["slug"] for tag in found.get("tags") or []}:
        raise Refused(
            f"{device.name} has no merged baseline (tag {sections.MANAGED}), so a push would remove what NetBox does "
            "not know: run automation/intent-baseline.sh for it and merge that branch first"
        )
    result = api.api("POST", f"dcim/devices/{found['id']}/render-config", json={"for_push": True})
    if not isinstance(result, dict) or not isinstance(result.get("content"), str):
        raise ValueError("NetBox did not render a configuration")
    return result["content"]


def _refuse_unsafe(changes):
    for item in changes:
        for line in item["parents"] + item["lines"]:
            if not SAFE_LINE.fullmatch(line.strip()):
                raise Refused(
                    f"refusing to send {line.strip()[:80]!r}: at most 240 characters, only printable ASCII without '?'"
                )


def _refuse_missing_secrets(names):
    """TEMPLATE_SECRETS: the passwords of the templates as JSON, given only to a job that sends (automation/secrets.yml)."""
    stored = json.loads(os.environ.get("TEMPLATE_SECRETS") or "{}")
    if missing := [name for name in names if not stored.get(name)]:
        raise Refused(
            f"no password stored for {', '.join(missing)}: sh setup.sh template-password NAME on the server"
        )
    for name in names:
        if not re.fullmatch(r"[\x21-\x3e\x40-\x7e]{1,128}", stored[name]):
            raise Refused(
                f"the password {name} has a character a switch would misread: a space, ? or an accent"
            )


def push(device, raw, approval=None, *, verify=False, render=None, blocks=(), resend=False):
    """Gate one push. `render(device, facts)` returns NetBox's configuration (default: `rendered`, the NetBox API).
    `blocks`, `resend`: see sections.plan."""

    def work(facts, config):
        result = sections.plan(
            *(device.platform, standard(device.platform), config, (render or rendered)(device, facts)),
            address=device.address,
            uplinks=device.transit_ports,
            exception=True,  # change.observed has decided
            names=blocks,
            resend=resend and not verify,
        )
        if observed.leftover_secrets(sections.render(result["changes"])):
            raise Refused(
                "a template holds a password: write {{ 'NAME' | secret }} there (docs/intent-push.md, Passwords)"
            )
        return result

    return gate(device, raw, approval, work, verify=verify)


def gate(device, raw, approval, work, *, verify=False):
    """What every kind of push has in common; returns Ansible vars. With an approval also archive the old configuration.
    `work(facts, config)` works out the changes (sections.plan, handover.plan)."""
    if raw is None:
        return {"target": change.target(device)}
    facts, config = change.observed(device, raw)
    try:
        result = work(facts, config.decode())
    except ValueError as error:
        raise Refused(str(error)) from None
    changes, confirm = result["changes"], result.get("confirm", [])
    _refuse_unsafe([*changes, {"parents": [], "lines": confirm}])
    send = result.get("send") or sections.render(changes)
    if verify:
        if changes or confirm:
            raise Refused(
                "verification failed; the switch still differs from what was planned:\n" + send
            )
        return {"status": "verified running config", "asset": device.name}
    document = {
        "target": asdict(device),
        "serial": facts.serial,
        "blocks": result["blocks"],
        "running_sha256": sha256(result["running"].encode()).hexdigest(),
        "intended_sha256": sha256(result["intended"].encode()).hexdigest(),
        "changes": [*changes, *confirm],
    }
    if approval and approval != change.digest(document):
        raise Refused("the switch, NetBox or the changes moved since the plan; plan again")
    converged = not changes and not confirm
    login = result.get("login")
    names = sections.secret_names(changes)
    if approval:
        _refuse_missing_secrets([*names, *([login["secret"]] if login else [])])
    revision = backup.save(device, config, facts=facts) if approval and not converged else None
    return {
        "sha256": change.digest(document),
        "plan": document,
        "converged": converged,
        "config_sha256": sha256(config).hexdigest(),
        "backup": revision,
        "send": send,
        "rollback": sections.render(result["rollback"]),
        "left": result.get("left", []),
        "write": {
            "asset": device.name,
            "platform": device.platform,
            "changes": changes,
            "commands": [line for c in changes for line in c["parents"] + c["lines"]],
            "confirm": [
                {"command": line, "prompt": r"\[confirm\]", "answer": "y", "newline": False}
                for line in confirm
            ],
            "secrets": names,
        }
        | ({"login": login, "private": True} if login else {})
        | result.get("write", {}),
    }
