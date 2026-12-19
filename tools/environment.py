"""The one secret-free operator file for an installation (examples/appliance/environment.yml).

It names the host, the Git repositories, the backup target and the inventory feed sources. Job credentials are
not here: their names live in automation/secrets.yml and their values in OpenBao; jobs run in Semaphore.
`python -m tools.environment FILE` validates a file and prints where each credential must be stored.
"""

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from netops_inventory.model import identifier, load

from . import credentials

SAMPLE = Path("examples/appliance/environment.yml")


def secure_url(value, scheme):
    u = urlsplit(value)
    if (
        u.scheme != scheme
        or not u.hostname
        or u.password is not None
        or u.query
        or u.fragment
        or u.port == 0
        or u.username != ("git" if scheme == "ssh" else None)
        or not re.fullmatch(r"[a-zA-Z0-9.-]+", u.hostname)
        or not re.fullmatch(r"/[a-zA-Z0-9._/-]*|", u.path)
        or ".." in u.path.split("/")
        or (scheme == "ssh" and not u.path.endswith(".git"))
        or u.geturl() != value
    ):
        raise ValueError("expected a credential-free HTTPS URL or ssh://git@host/repository.git")


def validate(cfg):
    sample = load(SAMPLE)
    if cfg.keys() != sample.keys() or any(
        cfg[k].keys() != sample[k].keys() for k in ("settings", "git")
    ):
        raise ValueError("unknown or missing environment setting")
    if not isinstance(cfg["hostname"], str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9.-]{0,251}", cfg["hostname"]
    ):
        raise ValueError("invalid hostname")
    if type(cfg["interval_minutes"]) is not int or not 1 <= cfg["interval_minutes"] <= 1440:
        raise ValueError("interval must be 1..1440 minutes")
    git = cfg["git"]
    for name in ("project", "archive", "review", "api"):
        secure_url(git[name], "ssh" if name in ("project", "archive") else "https")
    if (
        git["platform"] not in ("github", "gitea")
        or git["project"] == git["archive"]
        or git["branch"] != "main"
        or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", git["repository"])
    ):
        raise ValueError("expected distinct private repositories on protected main")
    values = cfg["settings"]
    ZoneInfo(values["NETDISCO_TIMEZONE"])
    if type(values["MAC_MAX_AGE"]) is not int or not 1 <= values["MAC_MAX_AGE"] <= 86400:
        raise ValueError("invalid MAC age")
    for path in (git["known_hosts"], values["RESTIC_PASSWORD_FILE"]):
        if not re.fullmatch(r"/[A-Za-z0-9/_\-.]+", path) or ".." in path.split("/"):
            raise ValueError("invalid trust or custody file path")
    repo = values["RESTIC_REPOSITORY"]
    if (
        not re.fullmatch(r"(?:/|sftp:[A-Za-z0-9_.@-]+:/)[A-Za-z0-9/_.-]+", repo)
        or ".." in repo.split("/")
        or repo.startswith("/srv/netops")
    ):
        raise ValueError("expected an external mount or SFTP repository")
    recipients = values["AGE_RECIPIENTS"]
    if not isinstance(recipients, list) or any(
        not re.fullmatch(r"age1[a-z0-9]{58}", k) for k in recipients
    ):
        raise ValueError("expected public age recipients only")
    if not isinstance(cfg["sources"], dict):
        raise ValueError("expected named sources")
    for name in cfg["sources"]:
        identifier(name)
    return cfg


def describe(cfg):
    """Where every credential value goes in OpenBao (names only)."""
    validate(cfg)
    doc = credentials.load()
    mount = doc["mount"]
    return {
        "sources": {k: f"{mount}/{doc['collector']}/{k}" for k in cfg["sources"]},
        "jobs": {
            path: {
                "path": f"{mount}/{path}",
                "fields": sorted({f.removesuffix("@file") for f in fields.values()}),
            }
            for path, fields in doc["paths"].items()
        },
    }


if __name__ == "__main__":
    from netops.feeds import validate as validate_source

    cfg = validate(load(Path(sys.argv[1])))
    for source in cfg["sources"].values():
        validate_source(source)
    print(json.dumps(describe(cfg), indent=2))
