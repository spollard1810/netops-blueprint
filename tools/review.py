"""Change review for pull requests: what each changed file under changes/ would do to the switch it names.

`python -m tools.review report --base REV --observed DIR [--inventory FILE]`
    Markdown for every changes/*.yml added or modified since REV (`git diff REV...HEAD`). A description change is
    compared with the observed state (a clone of the observed-state repository, written by netops.observed): what
    the switch has now, what the file says it has (`before`), the new value, and the exact lines and their
    rollback. Exit 1 when the change cannot be applied as written: invalid file, unknown device, no observed state,
    other hardware, or the switch no longer has `before` (the apply would refuse too).
`python -m tools.review comment FILE`
    Post FILE as the pull request's review comment, replacing the previous one. Gitea API: NETOPS_GITEA (base URL),
    GITEA_TOKEN, REPOSITORY (owner/name), PULL_REQUEST (number).

CI runs both (.gitea/workflows/change-review.yml). The observed state is evidence, not approval: merging is the
approval, and the apply re-reads the live switch and refuses on drift.
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

from netops import change
from netops_inventory.model import inventory, load

MARKER = "<!-- netops-change-review -->"
DESCRIPTION = {"ticket", "device", "interface", "serial", "before", "after"}


def changed(base):
    out = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=AMR", f"{base}...HEAD", "--", "changes/*.yml"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [Path(line) for line in out.splitlines() if line]


def shown(value):
    return f"`{value}`" if value else "(none)"


def lines(interface, description):
    command = f" description {description}" if description else " no description"
    return f"interface {interface}\n{command}"


def last_commit(observed, path):
    out = subprocess.run(
        ["git", "-C", str(observed), "log", "-1", "--format=%h %cs", "--", path],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    return out if len(out) == 2 else ["unknown", "unknown"]


def description(path, doc, devices, observed):
    """(title, body, problems) for one interface-description change."""
    title = f"{path.as_posix()} · {doc.get('device')} {doc.get('interface')}"
    device = devices.get(doc["device"])
    if device is None:
        return title, "", [f"`{doc['device']}` is not in the reviewed inventory"]
    try:
        change.plan(device, path)
    except ValueError as error:
        return title, "", [f"invalid change file: {error}"]
    config = observed / "configs" / f"{device.name}.cfg"
    facts_file = observed / "facts" / f"{device.name}.yml"
    if not config.is_file() or not facts_file.is_file():
        return title, "", [f"no observed state for {device.name} yet (Oxidized has not published it)"]
    facts = load(facts_file)
    problems = []
    if str(facts.get("serial")) != doc["serial"]:
        problems.append(
            f"{device.name} reports serial `{facts.get('serial')}`, the file says `{doc['serial']}`"
        )
    commit, day = last_commit(observed, f"configs/{device.name}.cfg")
    checked = facts.get("checked", "unknown")
    try:
        current = change.current(config.read_text(encoding="utf-8"), doc["interface"])
    except ValueError:
        current = None
        problems.append(
            f"{doc['interface']} is not an endpoint port in the observed state of {device.name}"
        )
    if current is not None and current not in (doc["before"], doc["after"]):
        problems.append(
            f"{device.name} {doc['interface']} has {shown(current)} now, not `before` {shown(doc['before'])}: "
            "update `before`, or find out who changed the switch"
        )
    status = "already in place (the apply reports converged)" if current == doc["after"] else ""
    body = "\n".join(
        [
            "| | Description |",
            "|---|---|",
            f"| On the switch (read {checked}, observed commit {commit}, last change {day}) | "
            + (shown(current) if current is not None else "unknown")
            + " |",
            f"| `before` in this file | {shown(doc['before'])} |",
            f"| `after` (new) | {shown(doc['after'])} |",
            "",
            *([f"Note: {status}.", ""] if status else []),
            f"Lines sent to {device.name} ({device.platform}):",
            "```",
            lines(doc["interface"], doc["after"]),
            "```",
            "Rollback:",
            "```",
            lines(doc["interface"], doc["before"]),
            "```",
        ]
    )
    return title, body, problems


def report(base, observed, inventory_file):
    devices = {d.name: d for d in inventory(inventory_file)}
    observed = Path(observed)
    head = subprocess.run(
        ["git", "-C", str(observed), "log", "-1", "--format=%h %cs"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    out = [
        MARKER,
        "## Change review",
        "",
        f"Observed state at `{head or 'unavailable'}`. Merging approves the change; the apply re-reads the "
        "switch and refuses if it no longer matches `before`.",
        "",
    ]
    failed = False
    paths = changed(base)
    if not paths:
        out.append("No file under `changes/` was added or modified.")
    for path in paths:
        doc = load(path)
        if isinstance(doc, dict) and set(doc) == DESCRIPTION:
            title, body, problems = description(path, doc, devices, observed)
        else:
            title, problems = path.as_posix(), []
            body = (
                "Provisioning document: validated by `netops.provision` in the offline-acceptance checks. "
                "It has no interface lines to compare with the observed state."
            )
        failed |= bool(problems)
        out += [f"### {'❌' if problems else '✅'} {title}", ""]
        out += [f"- **{problem}**" for problem in problems] + ([""] if problems else [])
        out += [body, ""] if body else []
    return "\n".join(out).rstrip() + "\n", failed


def gitea(method, path, body=None):
    request = urllib.request.Request(
        os.environ["NETOPS_GITEA"].rstrip("/") + "/api/v1" + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "token " + os.environ["GITEA_TOKEN"],
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def comment(file):
    text = Path(file).read_text(encoding="utf-8")
    repo, number = os.environ["REPOSITORY"], int(os.environ["PULL_REQUEST"])
    for existing in gitea("GET", f"/repos/{repo}/issues/{number}/comments") or []:
        if existing["body"].startswith(MARKER):
            gitea("PATCH", f"/repos/{repo}/issues/comments/{existing['id']}", {"body": text})
            return
    gitea("POST", f"/repos/{repo}/issues/{number}/comments", {"body": text})


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tools.review")
    sub = parser.add_subparsers(dest="cmd", required=True)
    cmd = sub.add_parser("report")
    cmd.add_argument("--base", required=True)
    cmd.add_argument("--observed", required=True, type=Path)
    cmd.add_argument("--inventory", default=Path("inventory/devices.yml"), type=Path)
    sub.add_parser("comment").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    if args.cmd == "comment":
        comment(args.file)
        return 0
    text, failed = report(args.base, args.observed, args.inventory)
    sys.stdout.write(text)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
