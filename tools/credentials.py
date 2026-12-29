"""Reader for automation/secrets.yml (the single list of job credentials) and the OpenBao policies built from it.

`python -m tools.credentials mount | policy read|auto|write|act|editor|admin` is called by automation/openbao.sh, and
`job NAME plan|apply approved|unapproved` by automation/_secrets.yml before a run reads anything.
A job policy is exactly what the templates of its Semaphore project fetch (`role_paths`): read = read jobs and writer
plans (project NetOps), auto = the jobs that run by themselves (project NetOps automatic), write = writer applies (project
NetOps write), act = the port actions (project NetOps actions, which Node-RED may start). A path no job lists is in none.
editor = may store values but never read them back,
admin = everything, for the people who run the platform (instead of the first root token, which is deleted).
"""

import json
import re
import sys
from pathlib import Path

import yaml

FILE = Path(__file__).resolve().parents[1] / "automation" / "secrets.yml"
CATALOG = FILE.with_name("catalog.yml")
PATH = re.compile(r"[a-z0-9-]+/(?:[a-z0-9-]+|\{recorder\})")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*(?:\{RECORDER\}[A-Z0-9_]*)?")
FIELD = re.compile(r"[a-z][a-z0-9_]*(?:@(?:file|optional))?|\*")
# The templates gitops/semaphore/main.tf makes of a job with this `approval`: (role of the project, only plans).
TEMPLATES = {
    None: (("read", False),),
    "plan-sha256": (("read", True), ("write", False)),
    "reviewed-policy-file": (("auto", False),),
    "port-rules": (("act", False),),
}
# {job: paths} a run may go on without when nobody stored them. Every other listed path must exist.
OPTIONAL = {
    # A site has firewalls, ION routers or both.
    "backup": {"panos/read", "ion/read"},
    "backup_api": {"panos/read", "ion/read"},
    # Stored only once a template names a password; netops refuses a push that needs one which is not there.
    "intent": {"templates/write"},
}


def load(path=FILE):
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if doc.keys() != {"mount", "changes", "paths", "jobs"}:
        raise ValueError("secrets.yml needs exactly mount, changes, paths and jobs")
    for name, fields in doc["paths"].items():
        if not PATH.fullmatch(name) or not isinstance(fields, dict) or not fields:
            raise ValueError(f"{name}: expected <class>/<name> with ENV_VAR: field pairs")
        for key, field in fields.items():
            if not ENV_NAME.fullmatch(key) or not FIELD.fullmatch(field):
                raise ValueError(f"{name}: invalid {key}: {field}")
            if ("{RECORDER}" in key) != ("{recorder}" in name):
                raise ValueError(f"{name}: recorder placeholder in path and variable must match")
        if not name.endswith(("/read", "/write")) and name not in doc["changes"]:
            raise ValueError(
                f"{name}: the name does not say it, so list it under changes if it can change something"
            )
    for job, wanted in doc["jobs"].items():
        unknown = set(wanted) - doc["paths"].keys()
        if unknown:
            raise ValueError(f"{job}: unknown paths {sorted(unknown)}")
    for name, excepted in doc["changes"].items():
        if name not in doc["paths"] or [
            job for job in excepted if name not in doc["jobs"].get(job, [])
        ]:
            raise ValueError(f"changes: {name} is no path, or a job behind it does not list it")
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


def _check_grant(name, job, listed, changes):
    """Refuse a job's list that would hand a login to a project which must not have it. `changes`: secrets.yml."""
    approval = job.get("approval")
    if approval not in TEMPLATES:
        raise ValueError(f"{name}: unknown approval {approval}")
    if approval not in ("plan-sha256", "port-rules"):
        if found := sorted(p for p in listed if p.startswith("devices/")):
            raise ValueError(
                f"{name}: may not log in to switches, only writers and port actions: {found}"
            )
    if approval is None or job["access"] == "read":
        if found := sorted(
            p for p in listed if p.endswith("/write") or name not in changes.get(p, [name])
        ):
            raise ValueError(
                f"{name}: reads only or anyone may start it, so no login that can change something: {found}"
            )
    if approval == "reviewed-policy-file" and job.get("playbook") == "automation/fetch-api.yml":
        own = f"api-{job.get('api_profile', '').replace('_', '-')}/read"
        found = sorted(set(listed) - {own})
    else:
        found = sorted(p for p in listed if p.startswith("api-"))
    if found:
        raise ValueError(
            f"{name}: an API login goes only to the automatic job of its profile, which gets no other: {found}"
        )


def role_paths(doc, catalog=CATALOG):
    """{role: paths} that the runs of its project fetch, by the job catalog. Raises ValueError for a refused grant."""
    jobs = yaml.safe_load(Path(catalog).read_text(encoding="utf-8"))["jobs"]
    if differ := sorted(jobs.keys() ^ doc["jobs"].keys()):
        raise ValueError(f"catalog.yml and secrets.yml list different jobs: {differ}")
    # A plan reads the read twin of a write path, so listing this one would hand it to every plan of an archiving writer.
    if "archive/read" in doc["paths"]:
        raise ValueError("archive/read decrypts every configuration: it is for people only")
    # `{recorder}` becomes a wildcard in the policy, which would also cover any other entry beside it.
    for path in doc["paths"]:
        if path.endswith("/{recorder}"):
            prefix = path.removesuffix("{recorder}")
            if beside := [p for p in doc["paths"] if p != path and p.startswith(prefix)]:
                raise ValueError(f"{path}: its wildcard would also grant {beside}")
    roles = {"read": set(), "auto": set(), "write": set(), "act": set()}
    polls = {}
    for name, job in jobs.items():
        _check_grant(name, job, doc["jobs"][name], doc["changes"])
        if job.get("playbook") == "automation/fetch-api.yml":
            if (other := polls.setdefault(job.get("api_profile"), name)) != name:
                raise ValueError(
                    f"{other} and {name} have the same API profile: only one job asks for it"
                )
        for role, plan in TEMPLATES[job.get("approval")]:
            paths = job_paths(doc, name, plan)
            variables = [key for path in paths for key in doc["paths"][path]]
            if len(variables) != len(set(variables)):
                raise ValueError(f"{name}: competing logins for the same variables: {paths}")
            roles[role].update(paths)
    return {role: sorted(paths) for role, paths in roles.items()}


def job_grant(doc, name, *, plan, approved, catalog=CATALOG):
    """What one run of a job may read, refused like the policies (`role_paths`): {"paths": [...], "optional": [...]}.

    A job that needs an approval digest and got none only plans, whatever the caller asked for.
    """
    role_paths(doc, catalog)
    if name not in doc["jobs"]:
        raise ValueError(f"add {name} to jobs: in automation/secrets.yml and automation/catalog.yml")
    job = yaml.safe_load(Path(catalog).read_text(encoding="utf-8"))["jobs"][name]
    paths = job_paths(doc, name, plan or (job.get("approval") == "plan-sha256" and not approved))
    return {"paths": paths, "optional": sorted(OPTIONAL.get(name, set()).intersection(paths))}


def _glob(path):
    return path.replace("{recorder}", "*")


def policy(doc, role, catalog=CATALOG):
    """OpenBao ACL policy text for one role."""
    mount = doc["mount"]
    rule = 'path "{}/data/{}" {{ capabilities = [{}] }}'
    if role in ("read", "auto", "write", "act"):
        paths = role_paths(doc, catalog)[role]
        lines = [rule.format(mount, _glob(p), '"read"') for p in paths]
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
    match sys.argv[1:]:
        case ["mount"]:
            # openbao.sh asks for the mount first, so a refused grant stops it before it writes any policy.
            role_paths(cfg)
            print(cfg["mount"])
        case ["policy", role]:
            print(policy(cfg, role), end="")
        case ["job", name, ("plan" | "apply") as mode, ("approved" | "unapproved") as answer]:
            grant = job_grant(cfg, name, plan=mode == "plan", approved=answer == "approved")
            print(json.dumps(grant))
        case _:
            raise SystemExit(
                "usage: python -m tools.credentials mount | policy read|auto|write|act|editor|admin"
                " | job NAME plan|apply approved|unapproved"
            )
