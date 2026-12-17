"""One reviewed nonsecret environment. No shell parsing or aggregate credential export."""

import json
import os
import re
import shlex
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from netops_inventory.model import identifier, load

from . import identity

SAMPLE = Path("examples/appliance/environment.yml")
FILE_KEYS = {"AGE_IDENTITY_FILE", "GIT_KEY_FILE"}
ARCHIVE = {"archive", "audit", "report", "switch-write"}
PROFILES = {
    "project": (),
    "audit": (),
    "report": ("NETBOX_URL",),
    "publish": ("NETBOX_URL",),
    "archive": ("KNOWN_HOSTS",),
    "switch-read": ("KNOWN_HOSTS",),
    "switch-write": ("KNOWN_HOSTS",),
    "monitoring": ("SWIS_URL",),
    "netdisco": ("NETDISCO_TIMEZONE", "MAC_MAX_AGE"),
    "cameras": ("NETDISCO_TIMEZONE", "MAC_MAX_AGE"),
    "queue": ("NETDISCO_TIMEZONE", "MAC_MAX_AGE", "NETDISCO_URL", "NETBOX_URL"),
    "panos": (),
    "ion": ("ION_URL",),
    "diode": ("DIODE_URL",),
    "controller": ("CONTROLLER_HOST",),
    "renovate": (),
}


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
    if (
        not isinstance(cfg["hostname"], str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,251}", cfg["hostname"])
        or type(cfg["certificate_days"]) is not int
        or not 7 <= cfg["certificate_days"] <= 365
    ):
        raise ValueError("invalid initial settings")
    if cfg.keys() != sample.keys() or any(
        cfg[k].keys() != sample[k].keys() for k in ("settings", "git", "profiles")
    ):
        raise ValueError("unknown or missing environment setting")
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
    for name, value in values.items():
        if name.endswith("_URL") or name == "CONTROLLER_HOST":
            secure_url(value, "https")
    ZoneInfo(values["NETDISCO_TIMEZONE"])
    if type(values["MAC_MAX_AGE"]) is not int or not 1 <= values["MAC_MAX_AGE"] <= 86400:
        raise ValueError("invalid MAC age")
    for path in [
        git["known_hosts"],
        values["KNOWN_HOSTS"],
        values["RESTIC_PASSWORD_FILE"],
        values["REQUESTS_CA_BUNDLE"],
    ]:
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
        not re.fullmatch(r"age1[a-z0-9]{58}", key) for key in recipients
    ):
        raise ValueError("expected public age recipients only")
    for profile, rule in cfg["profiles"].items():
        if (
            set(rule) != {"enabled", "fields"}
            or type(rule["enabled"]) is not bool
            or rule["fields"].keys() != sample["profiles"][profile]["fields"].keys()
        ):
            raise ValueError("wrong credential scope")
        for field in rule["fields"].values():
            identifier(field)
        if len(set(rule["fields"].values())) != len(rule["fields"]):
            raise ValueError("duplicate secret binding")
        if rule["enabled"] and profile in ("archive", "switch-write") and not recipients:
            raise ValueError("archive recipients required")
    return cfg


def describe(cfg):
    validate(cfg)
    return {
        "sources": {k: f"netops/sources/{k}" for k in cfg["sources"]},
        "vault": {
            p: {
                "enabled": r["enabled"],
                "path": f"netops/jobs/{p}",
                "fields": list(r["fields"].values()),
            }
            for p, r in cfg["profiles"].items()
        },
    }


def public(cfg, profile):
    values = cfg["settings"]
    git = cfg["git"]
    result = {k: str(values[k]) for k in PROFILES[profile]}
    if profile in ARCHIVE | {"project"}:
        result["GIT_KNOWN_HOSTS"] = git["known_hosts"]
        if profile == "project":
            result.update(GIT_URL=git["project"], GIT_BRANCH=git["branch"])
        else:
            result.update(BACKUP_REMOTE=git["archive"])
            if values["AGE_RECIPIENTS"]:
                result["AGE_RECIPIENTS"] = " ".join(values["AGE_RECIPIENTS"])
    if profile == "publish":
        result.update(GIT_REVIEW_URL=git["review"], CONTROLLER_HOST=values["CONTROLLER_HOST"])
    if profile == "renovate":
        result.update(
            RENOVATE_ENDPOINT=git["api"],
            RENOVATE_REPOSITORY=git["repository"],
            RENOVATE_PLATFORM=git["platform"],
        )
    if profile not in {
        "project",
        "audit",
        "archive",
        "switch-read",
        "switch-write",
        "netdisco",
        "cameras",
    }:
        result["REQUESTS_CA_BUNDLE"] = values["REQUESTS_CA_BUNDLE"]
    return result


def grant(name):
    # Only the owner-managed exact role can read this leaf. The feed reader gets no jobs access.
    if name not in PROFILES:
        raise ValueError("unrecognized role")
    root = json.loads((identity.RECOVERY / "vault.json").read_text())["root_token"]
    role = "job-" + name
    url = "auth/approle/role/" + role
    identity.vault(
        "sys/policies/acl/" + role,
        {"policy": f'path "netops/data/jobs/{name}" {{ capabilities = ["read"] }}'},
        root,
    )
    identity.vault(url, {"token_policies": [role], "token_ttl": "2m", "token_max_ttl": "2m"}, root)
    login = identity.STATE / "jobs" / (name + ".json")
    if not login.exists():
        identity.save(
            login,
            {
                "role_id": identity.vault(url + "/role-id", token=root)["data"]["role_id"],
                "secret_id": identity.vault(url + "/secret-id", {}, root)["data"]["secret_id"],
            },
        )


def disable(name):
    if name not in PROFILES:
        raise ValueError("unknown profile")
    path = identity.STATE / "jobs" / (name + ".json")
    if path.exists():
        root = json.loads((identity.RECOVERY / "vault.json").read_text())["root_token"]
        role = "job-" + name
        identity.vault(
            "sys/policies/acl/" + role,
            {"policy": f'path "netops/data/jobs/{name}" {{ capabilities = ["deny"] }}'},
            root,
        )
        identity.vault(
            "auth/approle/role/" + role + "/secret-id/destroy",
            {"secret_id": json.loads(path.read_text())["secret_id"]},
            root,
        )
        path.unlink()


def lookup(name):
    login = json.loads((identity.STATE / "jobs" / (name + ".json")).read_text())
    token = identity.vault("auth/approle/login", login)["auth"]["client_token"]
    try:
        return identity.vault("netops/data/jobs/" + name, token=token)["data"]["data"]
    finally:
        identity.vault("auth/token/revoke-self", {}, token)


@contextmanager
def inject(cfg, name):
    validate(cfg)
    profile = cfg["profiles"][name]
    if not profile["enabled"]:
        raise ValueError("enable this profile first")
    env = public(cfg, name)
    data = lookup(name)
    if set(data) != set(profile["fields"].values()):
        raise ValueError("missing or unexpected Vault fields")
    with TemporaryDirectory(dir="/run" if os.name == "posix" and os.geteuid() == 0 else None) as work:
        for key, field in profile["fields"].items():
            value = data[field]
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ValueError("invalid credential")
            if key in FILE_KEYS:
                dest = Path(work) / key
                identity.save(dest, value.rstrip() + "\n")
                value = str(dest)
            elif not value.isprintable():
                raise ValueError("invalid credential")
            env[key] = value
        yield env


def execution_image(env, op, options):
    # Bind only reviewed inventory and the secret files needed for this one job. Pass other
    # fields through stdin, never as Docker environment metadata or process arguments.
    project = Path("/etc/netops-private/project")
    inventory = project / "inventory"
    if not (inventory / "devices.yml").is_file():
        raise ValueError("missing reviewed project inventory")
    output = identity.STATE / "intent-output"
    output.mkdir(mode=0o700, exist_ok=True)
    image = "netops.local/ee:" + Path("VERSION").read_text().strip()
    expected = Path("deploy/appliance/ee.lock").read_text().strip()
    if not (identity.STATE / "ee-loaded").exists():
        subprocess.run(
            ["docker", "load", "-i", "manifests/ee.tar.zst"], stdout=subprocess.DEVNULL, check=True
        )
        (identity.STATE / "ee-loaded").touch()
    actual = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image], text=True
    ).strip()
    if actual != expected:
        raise ValueError("execution image mismatch")
    cmd = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "-i",
        "--network=host",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=0:0",
        "--tmpfs=/tmp:rw,nodev,nosuid,mode=1777",
        "--workdir=/project",
        "--memory=768m",
        "--cpus=1",
        "-e",
        "HOME=/tmp",
        "-e",
        "PYTHONPATH=/opt/netops/lib",
        "-e",
        "GIT_TERMINAL_PROMPT=0",
    ]
    for location, target, mode in [
        (inventory, "inventory", "ro"),
        (Path("intent"), "intent", "ro"),
        (Path("catalog"), "catalog", "ro"),
        (output, "output", "rw"),
    ]:
        cmd.extend(["-v", f"{location.resolve()}:/project/{target}:{mode}"])
    for key in FILE_KEYS | {"GIT_KNOWN_HOSTS", "KNOWN_HOSTS", "REQUESTS_CA_BUNDLE"}:
        if key in env:
            path = Path(env[key])
            if not path.is_file():
                raise ValueError("missing key or trust file")
            env[key] = "/run/" + key
            cmd.extend(["-v", f"{path.resolve()}:{env[key]}:ro"])
    program = "import os,sys,json; os.environ.update(json.load(sys.stdin)); from netops.cli import main; sys.exit(main())"
    cmd.extend(
        [
            "--entrypoint",
            "/opt/netops/python/bin/python3.12",
            expected,
            "-c",
            program,
            "--inventory",
            "inventory/devices.yml",
            op,
            *options,
        ]
    )
    result = subprocess.run(cmd, input=json.dumps(env).encode())
    if result.returncode:
        raise SystemExit(result.returncode)


def bindings(cfg):
    result = {}
    for name, profile in cfg["profiles"].items():
        if not profile["enabled"]:
            continue
        public_values = public(cfg, name)
        fields = []
        inputs = {}
        env = {}
        files = {}
        for key, source in profile["fields"].items():
            field = key.lower()
            inputs[field] = {
                "secret_backend": "netops",
                "secret_path": "jobs/" + name,
                "secret_key": source,
            }
            fields.append(
                {
                    "id": field,
                    "label": key,
                    "type": "string",
                    "secret": True,
                    "multiline": key in FILE_KEYS,
                }
            )
            if key in FILE_KEYS:
                files["template." + field] = "{{ " + field + " }}"
                env[key] = "{{ tower.filename." + field + " }}"
            else:
                env[key] = "{{ " + field + " }}"
        if name == "project":
            result[name] = {
                "type": "Source Control",
                "settings": public_values,
                "inputs": {"ssh_key_data": inputs["git_key_file"]},
            }
            continue
        injectors = {"env": env | public_values}
        if files:
            injectors["file"] = files
        result[name] = {
            "type": {
                "name": "NetOps environment | " + name,
                "kind": "cloud",
                "inputs": {"fields": fields, "required": list(inputs)},
                "injectors": injectors,
            },
            "inputs": inputs,
        }
    return result


def command(cfg, args):
    if not args:
        print(json.dumps(describe(cfg), indent=2))
        return
    action, *params = args
    if action == "check" and len(params) == 1:
        with inject(cfg, params[0]) as env:
            for key in ("KNOWN_HOSTS", "GIT_KNOWN_HOSTS", "REQUESTS_CA_BUNDLE"):
                if key in env and not Path(env[key]).is_file():
                    raise ValueError("missing trust file")
            print("Resolved fields:", ", ".join(sorted(env)))
        return
    if action == "bindings" and not params:
        validate(cfg)
        print(json.dumps(bindings(cfg), indent=2))
        return
    if action == "project" and not params:
        with inject(cfg, "project") as env:
            cmd = (
                "ssh -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile="
                + shlex.quote(env["GIT_KNOWN_HOSTS"])
                + " -i "
                + shlex.quote(env["GIT_KEY_FILE"])
            )
            result = subprocess.run(
                [
                    "git",
                    "ls-remote",
                    "--exit-code",
                    "--refs",
                    "--",
                    env["GIT_URL"],
                    "refs/heads/" + env["GIT_BRANCH"],
                ],
                env={
                    "PATH": "/usr/bin:/bin",
                    "GIT_SSH_COMMAND": cmd,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                },
                cwd="/",
                check=True,
                capture_output=True,
                timeout=25,
            )
            print(result.stdout.decode().split()[0])
        return
    if action == "run" and len(params) >= 2:
        profile, op, *options = params
        permitted = {
            "archive": {"backup"},
            "audit": {"intent-audit", "intent-fleet", "intent-adopt", "config-diff", "compliance"},
            "report": {"intent-report"},
            "publish": {"intent-fields", "intent-publish"},
            "netdisco": {"neighbors", "mac"},
            "monitoring": {"solarwinds"},
            "switch-read": {"collect"},
            "cameras": {"cameras"},
            "panos": {"collect"},
            "ion": {"collect"},
        }
        if op not in permitted.get(profile, ()):
            raise ValueError("not a permitted profile operation")
        with inject(cfg, profile) as env:
            # Execute immutable packaged code, not Python or shell from an inventory checkout.
            execution_image(env, op, options)
        return
    raise ValueError("expected check PROFILE, project or run PROFILE OPERATION")


if __name__ == "__main__":
    import sys

    from netops.feeds import validate as validate_source

    cfg = validate(load(Path(sys.argv[1])))
    for name, source in cfg["sources"].items():
        identifier(name)
        validate_source(source)
    print(json.dumps(describe(cfg), indent=2))
