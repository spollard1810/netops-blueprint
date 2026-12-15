import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pyrage

from netops_inventory.model import Device


def save(device: Device, config: bytes) -> str:
    if not config:
        raise ValueError("cannot back up empty configuration")
    remote = os.environ["BACKUP_REMOTE"]
    url = urlsplit(remote)
    if url.scheme != "ssh" or not url.hostname or url.password or url.query or url.fragment:
        raise ValueError("use an SSH remote with a repository-scoped deploy key")
    recipients = [pyrage.x25519.Recipient.from_str(k) for k in os.environ["AGE_RECIPIENTS"].split()]
    if not recipients:
        raise ValueError("backup recipients required")
    encrypted = pyrage.encrypt(config, recipients)
    with TemporaryDirectory() as directory:

        def git(*args):
            return (
                subprocess.run(
                    [
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "core.sshCommand=ssh -o BatchMode=yes -o StrictHostKeyChecking=yes",
                        *args,
                    ],
                    cwd=directory,
                    capture_output=True,
                    check=True,
                    timeout=90,
                )
                .stdout.decode()
                .strip()
            )

        git("clone", "--depth=1", "--branch", "main", "--no-checkout", "--", remote, ".")
        git("read-tree", "HEAD")
        # Only ciphertext ever touches disk; no checkout of untrusted Git paths.
        filename = f"{device.name}.age"
        Path(directory, filename).write_bytes(encrypted)
        blob = git("hash-object", "-w", "--no-filters", filename)
        git("update-index", "--add", "--cacheinfo", f"100644,{blob},{filename}")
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
