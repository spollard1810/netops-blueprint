"""Release observations are private, single-use JSON files, never raw command output."""

import json
import os
import tempfile
from pathlib import Path


def publish(observations):
    if not isinstance(observations, dict) or not observations:
        raise ValueError("release observations must be a nonempty object")
    path = Path(os.environ["NETOPS_GATE_RESULT"])
    if not path.is_absolute():
        raise ValueError("release evidence needs an absolute path")
    data = json.dumps(observations, sort_keys=True, allow_nan=False)
    if len(data) > 1024 * 1024:
        raise ValueError("release observations exceed 1 MiB")
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8") as stream:
        stream.write(data + "\n")
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)
