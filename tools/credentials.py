"""Reader for automation/secrets.yml (the single list of job credentials) and the OpenBao policies built from it.

`python -m tools.credentials mount | policy read|write|collector|editor | paths` is called by automation/openbao.sh.
Policies: read = every path except */write (project NetOps), write = every path (project NetOps write),
collector = feed-source credentials for `netopsctl sync`, editor = may store values but never read them back.
Plan records (`approvals`, automation/_approval.yml): read (plans) may write them but not read them, write
(applies) may read and list them but not write them, editor is denied them.
"""

import re
import sys
from pathlib import Path

import yaml

FILE = Path(__file__).resolve().parents[1] / "automation" / "secrets.yml"
PATH = re.compile(r"[a-z0-9-]+/(?:[a-z0-9-]+|\{recorder\})")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*(?:\{RECORDER\}[A-Z0-9_]*)?")
FIELD = re.compile(r"[a-z][a-z0-9_]*(?:@file)?")


def load(path=FILE):
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if doc.keys() != {"mount", "collector", "approvals", "paths", "jobs"}:
        raise ValueError("secrets.yml needs exactly mount, collector, approvals, paths and jobs")
    if not re.fullmatch(r"[a-z0-9-]+", doc["approvals"]) or any(
        p.split("/")[0] == doc["approvals"] for p in doc["paths"]
    ):
        raise ValueError("approvals: one path segment that no credential path uses")
    for name, fields in doc["paths"].items():
        if not PATH.fullmatch(name) or not isinstance(fields, dict) or not fields:
            raise ValueError(f"{name}: expected <class>/<name> with ENV_VAR: field pairs")
        for key, field in fields.items():
            if not ENV_NAME.fullmatch(key) or not FIELD.fullmatch(field):
                raise ValueError(f"{name}: invalid {key}: {field}")
            if ("{RECORDER}" in key) != ("{recorder}" in name):
                raise ValueError(f"{name}: recorder placeholder in path and variable must match")
    for job, wanted in doc["jobs"].items():
        unknown = set(wanted) - doc["paths"].keys()
        if unknown:
            raise ValueError(f"{job}: unknown paths {sorted(unknown)}")
    return doc


def job_paths(doc, job, plan=False):
    """Paths a job reads. A plan swaps every write path for its read twin, or drops it when none exists."""
    result = []
    for path in doc["jobs"][job]:
        if plan and path.endswith("/write"):
            path = path.removesuffix("write") + "read"
            if path not in doc["paths"]:
                continue
        if path not in result:
            result.append(path)
    return result


def _glob(path):
    return path.replace("{recorder}", "*")


def policy(doc, role):
    """OpenBao ACL policy text for one role."""
    mount = doc["mount"]
    rule = 'path "{}/data/{}" {{ capabilities = [{}] }}'
    records = doc["approvals"] + "/*"
    if role in ("read", "write"):
        # Read jobs may also queue Netdisco refreshes and use recorder API logins; only */write is write-only.
        lines = [
            rule.format(mount, _glob(p), '"read"')
            for p in doc["paths"]
            if role == "write" or not p.endswith("/write")
        ]
        if role == "read":
            lines.append(rule.format(mount, records, '"create", "update"'))
        else:
            lines.append(rule.format(mount, records, '"read"'))
            lines.append(f'path "{mount}/metadata/{records}" {{ capabilities = ["list"] }}')
    elif role == "collector":
        lines = [rule.format(mount, doc["collector"] + "/*", '"read"')]
    elif role == "editor":
        lines = [
            rule.format(mount, "*", '"create", "update"'),
            f'path "{mount}/metadata/*" {{ capabilities = ["list"] }}',
            rule.format(mount, records, '"deny"'),
            f'path "{mount}/metadata/{records}" {{ capabilities = ["deny"] }}',
        ]
    else:
        raise ValueError("role is read, write, collector or editor")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    cfg = load()
    if sys.argv[1:] == ["mount"]:
        print(cfg["mount"])
    elif sys.argv[1:] == ["paths"]:
        for name, fields in cfg["paths"].items():
            print(name, " ".join(f.removesuffix("@file") for f in fields.values()))
    elif len(sys.argv) == 3 and sys.argv[1] == "policy":
        print(policy(cfg, sys.argv[2]), end="")
    else:
        raise SystemExit(
            "usage: python -m tools.credentials mount | paths | policy read|write|collector|editor"
        )
