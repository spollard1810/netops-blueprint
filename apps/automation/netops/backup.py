import json
import os
import shlex
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from netops_inventory.model import Device


def archive_remote(variable="BACKUP_REMOTE"):
    """The repository URL in `variable`: SSH only, authenticated by a repository-scoped deploy key."""
    remote = os.environ[variable]
    url = urlsplit(remote)
    if url.scheme != "ssh" or not url.hostname or url.password or url.query or url.fragment:
        raise ValueError("use an SSH remote with a repository-scoped deploy key")
    return remote


def recipients():
    import pyrage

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


def commit(remote, files, message, *, drop=(), author, key_variable="GIT_KEY_FILE"):
    """One commit on main with `files` ({path: bytes}) and without what matches `drop` and is not in `files`. Returns
    its ID, or main's when that has exactly this already.

    The repository holds every device, so only the list of files is fetched, never their contents. No checkout: nothing
    in the repository decides where a file is written here. Several fetches and jobs write at once; whoever loses the
    race starts again from the new main.
    """
    for last in (False, False, True):
        with TemporaryDirectory() as directory:

            def git(*args, directory=directory):
                return archive_git(directory, *args, key_variable=key_variable).decode().strip()

            git(
                *("clone", "--depth=1", "--filter=blob:none", "--branch", "main", "--no-checkout"),
                *("--", remote, "."),
            )
            git("read-tree", "HEAD")
            before = git("rev-parse", "HEAD^{tree}")
            stale = git("ls-files", "--", *drop).splitlines() if drop else []
            if stale := [path for path in stale if path not in files]:
                git("rm", "--cached", "-q", "--", *stale)
            scratch = Path(directory, ".netops-blob")
            for path, content in files.items():
                scratch.write_bytes(content)
                blob = git("hash-object", "-w", "--no-filters", scratch.name)
                git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
            # --missing-ok: without it Git would now fetch every file to see that it exists.
            tree = git("write-tree", "--missing-ok")
            if tree == before:
                return git("rev-parse", "HEAD")
            made = git(
                *("-c", f"user.name={author}", "-c", "user.email=netops@localhost"),
                *("commit-tree", tree, "-p", "HEAD", "-m", message),
            )
            try:
                git("push", "origin", f"{made}:refs/heads/main")
            except subprocess.CalledProcessError:
                if last:
                    raise
                continue
            return made


def save(device: Device, config: bytes, *, facts=None, unchanged=False) -> str:
    """Encrypted here, before anything is written to disk; returns the archive commit. `unchanged`: the archive has this
    configuration already, so only its receipt is written: every encryption is a new file of full size to Git."""
    import pyrage

    if not config:
        raise ValueError("cannot back up empty configuration")
    remote = archive_remote()
    keys = recipients()
    sidecar = f"{device.name}.receipt.age"
    files = {} if unchanged else {f"{device.name}.age": pyrage.encrypt(config, keys)}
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
        files[sidecar] = pyrage.encrypt(json.dumps(metadata).encode(), keys)
    message = f"Snapshot {device.name} ({device.platform})"
    return commit(remote, files, message, drop=[sidecar], author="NetOps Backup")
