#!/usr/bin/env python
"""The digest of every file that is built into the runner image: `code-digest FOLDER`.

Runs while the image is built (Dockerfile) and in every job over what Semaphore has checked out (automation/_secrets.yml):
the same code gives the same lines. Which files: those that Dockerfile.dockerignore lets in. Documentation and Windows line
endings do not count; they change nothing a job does.
"""

import sys
from hashlib import sha256
from pathlib import Path

root = Path(sys.argv[1])
lines = (root / "deploy/runner/Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
named = [root / line[1:] for line in lines if line.startswith("!")]
files = {
    path
    for name in named
    for path in (name.rglob("*") if name.is_dir() else [name])
    if path.is_file() and path.suffix != ".md" and "__pycache__" not in path.parts
}
for path in sorted(files):
    text = path.read_bytes().replace(b"\r\n", b"\n")
    print(sha256(text).hexdigest(), path.relative_to(root).as_posix())
