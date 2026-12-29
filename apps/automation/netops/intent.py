"""Push NetBox intent: send what was changed in NetBox in a switch's NetBox-owned sections (standards/platforms/
<platform>.yml `push`), or what the blocks of the standard somebody chose (`offer`) have more than the switch. What somebody
changed on the switch by hand stays as it is (netops.sections). The device is only ever touched by automation/write/intent.yml.

Every push through `gate` (also firmware and handover) plans at any time, but is sent only inside the switch's reviewed
change window (WINDOWS). One run sends to at most BATCH switches, and to more than one only when their windows name
different failure domains and the same stop owner. The example values of standards/contexts plan too, and are never sent.

Like every writer gate (netops.change), this runs twice per job and never opens a device session:
`--emit-vars` names the target; `--emit-vars --observed -` takes the state the playbook captured, renders the
device in NetBox (main, i.e. merged branches only), and prints the exact changes plus a digest of everything
they depend on, with the Git commit of the job's code and settings. Apply needs that digest: if the switch, NetBox's
data, the changes or that commit moved since the plan, the digest differs and the push refuses. After the write,
`--verify` requires that nothing is left to change, and `--record` tells NetBox what the switch has now,
and `--counting` before it that the switch is being changed.
"""

import json
import os
import re
import subprocess
from dataclasses import asdict
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from netops_inventory import contexts, reviews

from . import Refused, backup, change, observed, sections

# A changed line goes to the switch CLI as typed: printable ASCII only, and no `?` (the CLI's help key).
SAFE_LINE = re.compile(r"[\x20-\x3e\x40-\x7e]{1,240}")
WINDOWS = Path("inventory/intent-windows.yml")
BATCH = 5  # switches one run may change
SHOWN = 20  # differences a plan lists; NetBox has them all


NO_UNDO = (
    "this switch cannot undo a change by itself: if the job loses it, or the result is not as planned, the lines stay on it, "
    "not saved, and a person has to take them back"
)
AGREED = "plugins/netops/agreed"  # NetBox: deploy/compose/netbox/netops_netbox/api


def _standards():
    return Path(os.environ.get("NETOPS_STANDARDS_DIR", "standards"))


def standard(platform):
    """The platform standard (the same file NetBox has as config context and Oxidized reads)."""
    path = _standards() / "platforms" / f"{platform}.yml"
    if not path.is_file():
        raise Refused(f"no configuration standard for platform {platform}")
    return contexts.load(path)[0]["standard"]


def _unreviewed(api, found):
    """Where the values NetBox has for a device differ from the reviewed files, in words. In NetBox somebody can change a config
    context, or the device's own context data, without a review."""
    from .netbox import every

    parents = {
        kind: contexts.parents(every(api, f"dcim/{path}"))
        for kind, path in (("roles", "device-roles"), ("platforms", "platforms"))
    }
    who = (found[key]["slug"] for key in ("platform", "site", "role", "device_type"))
    reviewed = contexts.Contexts(_standards().parent).merged(*who, parents)
    return contexts.unreviewed(found.get("config_context"), reviewed)


def rendered(device, facts, merged="", values=False):
    """What NetBox says about the device: `config`, what it renders (config template "Configuration standard", main branch);
    `agreed`, what it and the switch had when they were last the same (sections.settle); `scope`, the ports and VLANs that the
    branch with the number `merged` changed, or None for all; `approved`, the merge each port and VLAN has its values from;
    `unreviewed` (asked for with `values`), where its values are not those of the reviewed files; and its `id`."""
    from .netbox import NetBox

    api = NetBox()
    found = api.one("dcim/devices", name=device.name)
    if found is None:
        raise Refused(f"{device.name} is not in NetBox")
    if (found.get("serial") or "") != facts.serial:
        raise Refused(
            f"NetBox has serial {found.get('serial') or '(none)'} for {device.name}, the switch reports "
            f"{facts.serial}: look which switch it is, then correct NetBox"
        )
    if sections.MANAGED not in {tag["slug"] for tag in found.get("tags") or []}:
        raise Refused(
            f"{device.name} has no merged baseline (tag {sections.MANAGED}): nobody has looked yet at what NetBox says about "
            "its ports and VLANs. Press Baseline on its page in NetBox, then somebody else merges that branch"
        )
    try:
        result = api.api("POST", f"dcim/devices/{found['id']}/render-config", json={"for_push": True})
    except RuntimeError as problem:
        status = getattr(problem, "status", None)
        if status == 500:
            raise Refused(
                f"the configuration standard has a mistake for {device.name}: {problem.detail}"
            ) from None
        if status not in (400, 403, 404):
            raise Refused(f"{problem}: NetBox did not answer, try again") from None
        raise Refused(
            f"{problem}. The platform of {device.name} needs a config template in NetBox, and the jobs' login the right "
            "`render_config` on devices: `sh setup.sh apply` on the server sets both"
        ) from None
    if not isinstance(result, dict) or not isinstance(result.get("content"), str):
        raise ValueError("NetBox did not render a configuration")
    template = (result.get("configtemplate") or {}).get("name")
    if template != sections.TEMPLATE:
        raise Refused(
            f"NetBox renders {device.name} with the config template {template!r}. Only {sections.TEMPLATE!r} is reviewed: take "
            "the other one off the device, its role or its platform"
        )
    both = api.api("GET", f"{AGREED}/{found['id']}", params={"branch": merged} if merged else {})
    return {
        "id": found["id"],
        "config": result["content"],
        "agreed": both["agreed"],
        "scope": both["scope"],
        "approved": both.get("approved", {}),
        "unreviewed": _unreviewed(api, found) if values else [],
    }


def _approved(merges, changes):
    """The merges in NetBox the changes come from, the oldest first: [{branch, name, merged, by, on: [first lines]}]."""
    found = {}
    for item in changes:
        for head in item["parents"][:1] or [line.removeprefix("no ") for line in item["lines"]]:
            last = merges.get(head)
            for merge in [*last.get("also", []), last] if last else []:
                kept = {key: value for key, value in merge.items() if key != "also"}
                on = found.setdefault(merge["branch"], kept | {"on": []})["on"]
                on += [head] if head not in on else []
    return sorted(found.values(), key=lambda merge: (merge["merged"], merge["branch"]))


def _refuse_unsafe(changes):
    for item in changes:
        for line in item["parents"] + item["lines"]:
            if not SAFE_LINE.fullmatch(line.strip()):
                raise Refused(
                    f"refusing to send {line.strip()[:80]!r}: at most 240 characters, only printable ASCII without '?'"
                )


def _refuse_placeholders(changes):
    """Only what would be added: taking an example value off a switch is allowed."""
    for item in changes:
        for line in map(str.strip, item["lines"]):
            if not line.startswith("no ") and sections.PLACEHOLDER.search(line):
                raise Refused(
                    f"refusing to send the example value in {line[:80]!r}: put the real one in the standard"
                )


def _refuse_batch(windows):
    """NETOPS_SWITCHES: every switch the run was asked to change (automation/write/_gate.yml). The gate of each one
    checks all of them, so a run that breaks a rule sends nothing. One switch needs only its own window."""
    names = [name for name in dict.fromkeys(os.environ.get("NETOPS_SWITCHES", "").split(",")) if name]
    if len(names) < 2:
        return
    if len(names) > BATCH:
        raise Refused(f"{len(names)} switches in one run: at most {BATCH}")
    domains, owners = {}, set()
    for name in names:
        window = windows.get(name)
        if window is None:
            raise Refused(f"no change window for {name}: nothing is sent to any switch of this run")
        if missing := [key for key in ("failure_domain", "stop_owner") if key not in window]:
            raise Refused(
                f"the change window of {name} needs {' and '.join(missing)} to be sent with other switches"
            )
        domain = window["failure_domain"]
        if (other := domains.setdefault(domain.casefold(), name)) != name:
            raise Refused(
                f"{other} and {name} are in the same failure domain {domain}: push them in separate runs"
            )
        owners.add(window["stop_owner"])
    if len(owners) > 1:
        raise Refused(f"one run has one stop owner, its windows name {', '.join(sorted(owners))}")


def _revision():
    """The commit the job checked out: the platform's code with the reviewed settings on top (tools/setup/yours.py).
    None unless the files here are that commit's: then there is nothing a digest could name."""
    environment = {name: item for name, item in os.environ.items() if not name.startswith("GIT_")}

    def git(*args):
        return subprocess.run(
            ["git", *args],
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()

    try:
        head = git("rev-parse", "--verify", "HEAD^{commit}")
        # Untracked files, ignored ones too, matter where the gate reads settings from.
        if git("status", "--porcelain", "--untracked-files=no") or git(
            "ls-files", "--others", "--", "inventory", "standards", "changes", "catalog"
        ):
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    return head


def _window(device, facts, approval):
    """The switch's reviewed change window, as the plan shows it. Sending (`approval`) needs one that is open now;
    without one a plan can be looked at, not sent."""
    windows = reviews.windows(WINDOWS)
    window = (windows or {}).get(device.name)
    if window is None:
        if approval:
            raise Refused(
                f"no reviewed change window: add {device.name} to {WINDOWS.as_posix()} by pull request, then plan again"
            )
        return None
    if window["serial"] != facts.serial:
        raise Refused(
            f"the change window of {device.name} is for the switch with serial {window['serial']}, and this one has "
            f"{facts.serial}"
        )
    if approval:
        if not window["start"] <= datetime.now(UTC) < window["end"]:
            raise Refused(f"outside change window for {window['ticket']}")
        _refuse_batch(windows)
    return window | {key: window[key].isoformat(timespec="microseconds") for key in ("start", "end")}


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


def push(
    device,
    raw,
    approval=None,
    *,
    verify=False,
    render=None,
    blocks=(),
    resend=False,
    exact=False,
    merged="",
):
    """Gate one push. `render`: like `rendered`, the NetBox API, which is the default. `merged`: number of a merged NetBox
    branch; of the ports and VLANs only what it changed. `blocks`, `resend`, `exact`: see sections.plan."""

    def work(facts, config):
        if exact and not blocks:
            raise Refused(
                "only chosen blocks of the standard can be made exactly like the standard; ports and VLANs somebody changed "
                "on the switch are never put back"
            )
        netbox = (render or rendered)(device, facts, merged, bool(blocks))
        if other := netbox.get("unreviewed"):
            more = f"; and {len(other) - 5} more" if len(other) > 5 else ""
            raise Refused(
                f"NetBox has values for {device.name} that nobody reviewed, so nothing of the standard is sent: "
                f"{'; '.join(other[:5])}{more}. Change the file by pull request, or put the config context, or the device's "
                "own context data, back in NetBox"
            )
        result = sections.plan(
            *(device.platform, standard(device.platform), config, netbox["config"], netbox["agreed"]),
            address=device.address,
            uplinks=device.transit_ports,
            ap_ports=device.ap_ports,
            names=blocks,
            resend=resend and not verify,
            exact=exact,
            scope=netbox["scope"],
        )
        if more := result["left"][SHOWN:]:
            result["left"][SHOWN:] = [f"and {len(more)} more: NetOps > Changed on switches in NetBox"]
        if waiting := result["waiting"]:
            result["left"].append(
                f"changed in NetBox too, not part of this change: {', '.join(waiting)}"
            )
        added = [line for c in result["changes"] for line in c["lines"] if not line.startswith("no ")]
        if observed.leftover_secrets(chr(10).join(added)):
            raise Refused(
                "a template holds a password: write {{ 'NAME' | secret }} there (docs/intent-push.md, Passwords)"
            )
        if approval and not verify:
            _refuse_placeholders(result["changes"])
        approved = _approved(netbox.get("approved", {}), result["changes"])
        shown = sections.masked(sections.render(result["changes"]))
        return result | {
            "configuration_push": True,
            "approved": approved,
            "send": shown,
            "write": {"record": True},
        }

    return gate(device, raw, approval, work, verify=verify)


def counting(device, minutes):
    """Before a push: the switch can put its old configuration back within that time. NetBox must not take a backup read until then
    for what the switch has: it would count the change as done, and its end as somebody's work."""
    from .netbox import NetBox

    api = NetBox(token="AGREED_TOKEN")
    found = NetBox().one("dcim/devices", name=device.name)
    api.api("PATCH", f"{AGREED}/{found['id']}", json={"counting": minutes})
    return {"status": "NetBox knows that the switch is being changed", "asset": device.name}


def record(device, raw):
    """After a push: NetBox keeps that the switch has its values now. Otherwise the next change of the same line in NetBox
    would look as if somebody had changed the switch by hand. A later look at the switch's backup does the same (NetBox:
    netops_netbox/follow.py), unless NetBox was changed again before it."""
    from .netbox import NetBox

    facts, config = change.observed(device, raw)
    netbox, rules = rendered(device, facts), standard(device.platform)
    running, says = config.decode(), netbox["config"]
    agreed = sections.settle(device.platform, rules, running, says, netbox["agreed"])
    names = sections.compared(device.platform, rules, running)
    body = {
        "was": sha256(netbox["agreed"].encode()).hexdigest(),
        "agreed": agreed,
        "differences": sections.compare(device.platform, rules, running, says, agreed, names)["notes"],
    }
    NetBox(token="AGREED_TOKEN").api("PATCH", f"{AGREED}/{netbox['id']}", json=body)
    return {"status": "NetBox knows what the switch has", "asset": device.name}


def _check_size(changes, window):
    # Count actual commands, including every member of a split VLAN list. Parent lines just select context.
    commands = removals = 0
    for item in changes:
        for line in item["lines"]:
            commands += 1
            text = line.strip()
            if text.startswith(("no ", "default ", sections.ALLOWED + "remove ")) or text == "shutdown":
                removals += 1
            if text.startswith("no logging ") and "max_removals" not in window:
                raise Refused("removing a logging destination needs an explicit reviewed max_removals")
    if commands > window.get("max_commands", 20) or removals > window.get("max_removals", 5):
        raise Refused(f"change exceeds the reviewed limits: {commands} commands, {removals} removals")


def gate(device, raw, approval, work, *, verify=False):
    """What every kind of push has in common; returns Ansible vars. With an approval also archive the old configuration.
    `work(facts, config)` works out the changes (sections.plan, handover.plan). What else its approval is about, a ticket for
    example, is `reviewed`."""
    if raw is None:
        return {"target": change.target(device)}
    facts, config = change.observed(device, raw)
    # The lines the job sent. What NetBox got since its plan was approved is for the next push.
    planned = raw.get("planned") if verify else None
    try:
        result = work(facts, config.decode())
        window = None if verify else _window(device, facts, approval)
    except ValueError as error:
        if planned and not sections.unfinished(planned, planned, config.decode()):
            return {"status": "verified running config", "asset": device.name}
        raise Refused(str(error)) from None
    changes, confirm = result["changes"], result.get("confirm", [])
    if planned and result.get("configuration_push"):
        changes = sections.unfinished(planned, changes, config.decode())
        result["send"] = sections.masked(sections.render(changes))
    if result.get("configuration_push") and window:
        _check_size(changes, window)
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
    if window:
        document["window"] = window
    for key in ("approved", "reviewed"):
        if result.get(key):
            document[key] = result[key]
    if commit := _revision():
        document["revision"] = commit
    elif approval:
        raise Refused(
            "the job's files are not one unchanged Git commit: the push cannot be tied to what was reviewed"
        )
    if approval and approval != change.digest(document):
        raise Refused(
            "the switch, NetBox or the changes moved since the plan, or the code and settings did; plan again"
        )
    converged = not changes and not confirm
    login = result.get("login")
    names = sections.secret_names(changes)
    if approval:
        _refuse_missing_secrets([*names, *([login["secret"]] if login else [])])
    revision = backup.save(device, config, facts=facts) if approval and not converged else None
    commands = [line for c in changes for line in c["parents"] + c["lines"]]
    know, undoes = result.get("know", []), device.platform in sections.HIER_OS
    if not undoes and not converged:
        know = [*know, NO_UNDO]
    return {
        "sha256": change.digest(document),
        "plan": document,
        "converged": converged,
        "backup": revision,
        "send": send,
        "rollback": sections.render(result["rollback"]),
        "left": result.get("left", []),
        "know": know,
        "goes": result.get("goes", []),
        "write": {
            "asset": device.name,
            "platform": device.platform,
            "changes": changes,
            "commands": commands,
            "confirm": [
                {"command": line, "prompt": r"\[confirm\]", "answer": "y", "newline": False}
                for line in confirm
            ],
            "secrets": names,
        }
        | (
            {}
            if "how" in result.get("write", {}) or not undoes
            else {"minutes": change.minutes([*commands, *confirm])}
        )
        | ({"login": login, "private": True} if login else {})
        | result.get("write", {}),
    }
