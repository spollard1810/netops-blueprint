import json
import os
import shlex
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pyrage

from netops_inventory.model import Device


def archive_remote(variable="BACKUP_REMOTE"):
    """The repository URL in `variable`: SSH only, authenticated by a repository-scoped deploy key."""
    remote = os.environ[variable]
    url = urlsplit(remote)
    if url.scheme != "ssh" or not url.hostname or url.password or url.query or url.fragment:
        raise ValueError("use an SSH remote with a repository-scoped deploy key")
    return remote


def recipients():
    keys = [pyrage.x25519.Recipient.from_str(k) for k in os.environ["AGE_RECIPIENTS"].split()]
    if not keys:
        raise ValueError("backup recipients required")
    return keys


def archive_git(directory, *args, key_variable="GIT_KEY_FILE"):
    """Run git in `directory` over SSH with the deploy key named by `key_variable` and GIT_KNOWN_HOSTS."""
    ssh = "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes"
    if os.environ.get(key_variable) or os.environ.get("GIT_KNOWN_HOSTS"):
        ssh += " -F /dev/null -o IdentitiesOnly=yes -o IdentityAgent=none -o GlobalKnownHostsFile=/dev/null"
        ssh += " -i " + shlex.quote(os.environ[key_variable])
        ssh += " -o UserKnownHostsFile=" + shlex.quote(os.environ["GIT_KNOWN_HOSTS"])
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.sshCommand=" + ssh,
            *args,
        ],
        cwd=directory,
        capture_output=True,
        check=True,
        timeout=90,
    ).stdout


def save(device: Device, config: bytes, *, facts=None) -> str:
    if not config:
        raise ValueError("cannot back up empty configuration")
    remote = archive_remote()
    keys = recipients()
    encrypted = pyrage.encrypt(config, keys)
    if facts:
        metadata = {
            "name": device.name,
            "platform": device.platform,
            "address": device.address,
            "model": device.model,
            "hardware": facts.model,
            "serial": facts.serial,
            "firmware": facts.version,
            "captured": datetime.now(UTC).isoformat(),
            "digest": sha256(config).hexdigest(),
        }
    with TemporaryDirectory() as directory:

        def git(*args):
            return archive_git(directory, *args).decode().strip()

        git("clone", "--depth=1", "--branch", "main", "--no-checkout", "--", remote, ".")
        git("read-tree", "HEAD")
        # Only ciphertext ever touches disk; no checkout of untrusted Git paths.
        filename = f"{device.name}.age"
        Path(directory, filename).write_bytes(encrypted)
        blob = git("hash-object", "-w", "--no-filters", filename)
        git("update-index", "--add", "--cacheinfo", f"100644,{blob},{filename}")
        sidecar = f"{device.name}.receipt.age"
        if facts:
            Path(directory, sidecar).write_bytes(pyrage.encrypt(json.dumps(metadata).encode(), keys))
            receipt = git("hash-object", "-w", "--no-filters", sidecar)
            git("update-index", "--add", "--cacheinfo", f"100644,{receipt},{sidecar}")
        else:
            git("update-index", "--force-remove", sidecar)
        git(
            "-c",
            "user.name=NetOps Backup",
            "-c",
            "user.email=netops@localhost",
            "commit",
            "-m",
            f"Snapshot {device.name} ({device.platform})",
        )
        git("push", "origin", "HEAD:refs/heads/main")
        return git("rev-parse", "HEAD")
