"""Reader for automation/secrets.yml (the single list of job credentials) and the OpenBao policies built from it.

`python -m tools.credentials mount | policy read|auto|write|act|editor|admin` is called by automation/openbao.sh.
Policies: read = every path except */write (project NetOps), auto = only what the jobs that run by themselves need, never
a switch login (project NetOps automatic), write = every path (project NetOps write), act = what the port actions need
(project NetOps actions, which Node-RED may start),
editor = may store values but never read them back,
admin = everything, for the people who run the platform (instead of the first root token, which is deleted).
"""

import re
import sys
from pathlib import Path

import yaml

FILE = Path(__file__).resolve().parents[1] / "automation" / "secrets.yml"
CATALOG = FILE.with_name("catalog.yml")
PATH = re.compile(r"[a-z0-9-]+/(?:[a-z0-9-]+|\{recorder\})")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*(?:\{RECORDER\}[A-Z0-9_]*)?")
FIELD = re.compile(r"[a-z][a-z0-9_]*(?:@(?:file|optional))?|\*")


def load(path=FILE):
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if doc.keys() != {"mount", "paths", "jobs"}:
        raise ValueError("secrets.yml needs exactly mount, paths and jobs")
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


def automatic(doc, catalog=CATALOG):
    """Paths of the jobs whose approval is a reviewed file: anyone who may merge can change what they do."""
    jobs = yaml.safe_load(Path(catalog).read_text(encoding="utf-8"))["jobs"]
    paths = set()
    for name, job in jobs.items():
        if job.get("approval") == "reviewed-policy-file":
            paths.update(doc["jobs"][name])
    if found := sorted(path for path in paths if path.startswith("devices/")):
        raise ValueError(f"jobs that run by themselves may not log in to switches: {found}")
    return sorted(paths)


def actions(doc, catalog=CATALOG):
    """Paths of the port actions."""
    jobs = yaml.safe_load(Path(catalog).read_text(encoding="utf-8"))["jobs"]
    return sorted(
        {
            p
            for name, job in jobs.items()
            if job.get("approval") == "port-rules"
            for p in doc["jobs"][name]
        }
    )


def _glob(path):
    return path.replace("{recorder}", "*")


def policy(doc, role):
    """OpenBao ACL policy text for one role."""
    mount = doc["mount"]
    rule = 'path "{}/data/{}" {{ capabilities = [{}] }}'
    if role in ("read", "write"):
        # Read jobs may also queue Netdisco refreshes and use recorder API logins; only */write is write-only.
        lines = [
            rule.format(mount, _glob(p), '"read"')
            for p in doc["paths"]
            if role == "write" or not p.endswith("/write")
        ]
    elif role == "auto":
        lines = [rule.format(mount, _glob(p), '"read"') for p in automatic(doc)]
    elif role == "act":
        lines = [rule.format(mount, p, '"read"') for p in actions(doc)]
    elif role == "editor":
        lines = [
            rule.format(mount, "*", '"create", "update"'),
            f'path "{mount}/metadata/*" {{ capabilities = ["list"] }}',
        ]
    elif role == "admin":
        lines = [
            'path "*" { capabilities = ["create", "read", "update", "patch", "delete", "list", "sudo"] }'
        ]
    else:
        raise ValueError("role is read, auto, write, act, editor or admin")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    cfg = load()
    if sys.argv[1:] == ["mount"]:
        print(cfg["mount"])
    elif len(sys.argv) == 3 and sys.argv[1] == "policy":
        print(policy(cfg, sys.argv[2]), end="")
    else:
        raise SystemExit(
            "usage: python -m tools.credentials mount | policy read|auto|write|act|editor|admin"
        )
