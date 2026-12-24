"""Start the push job (catalog job `intent`) in Semaphore and wait for it; used by the Plan and Push scripts.

NetBox signs in to Semaphore as the service account `netbox` (automation/access.yml `services`), a task runner
in both projects; the token is a file mounted into the NetBox containers (PLUGINS_CONFIG semaphore_token_file).
Who pressed the button is decided by NetBox permissions on the scripts (gitops/netbox/access.yml) and recorded
in the task message and the NetBox job. Semaphore keeps the run history.
"""

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from django.conf import settings

QUEUED = ("waiting", "starting", "waiting_confirmation")
RUNNING = (*QUEUED, "running")
COLOR = re.compile(r"\x1b\[[0-9;]*m")
DIGEST = re.compile(r'"sha256": "([0-9a-f]{64})"')


def _config():
    return settings.PLUGINS_CONFIG["netops_netbox"]


def _call(method, path, body=None):
    config = _config()
    token = Path(config["semaphore_token_file"]).read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError(
            "Plan / Push is not set up yet: run sh automation/push-setup.sh on the platform host"
        )
    request = urllib.request.Request(
        config["semaphore_internal"].rstrip("/") + "/api" + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Semaphore {method} {path}: HTTP {error.code}") from None


def run(project, template, answers, message, timeout=900):
    """Run one task template with survey answers; return {status, output lines, url}. A task that did not start in time
    is cancelled; one that is already at work is left alone and its status is `running`."""
    pid = next((p["id"] for p in _call("GET", "/projects") if p["name"] == project), None)
    if pid is None:
        raise RuntimeError(f"Semaphore project {project!r} is not visible to the netbox account")
    tid = next(
        (t["id"] for t in _call("GET", f"/project/{pid}/templates") if t["name"] == template), None
    )
    if tid is None:
        raise RuntimeError(f"Semaphore template {template!r} not found in {project!r}")
    task = _call(
        "POST",
        f"/project/{pid}/tasks",
        {"template_id": tid, "environment": json.dumps(answers), "message": message[:250]},
    )
    deadline = time.monotonic() + timeout
    status = task["status"]
    while status in RUNNING and time.monotonic() < deadline:
        time.sleep(3)
        status = _call("GET", f"/project/{pid}/tasks/{task['id']}")["status"]
    if status in QUEUED:
        # Nobody waits for it any more, so it must not start later.
        _call("POST", f"/project/{pid}/tasks/{task['id']}/stop", {"force": True})
        status = f"cancelled: not started within {timeout} s, other jobs were running"
    # Semaphore writes the last lines a moment after it has called the task finished.
    for _ in range(10):
        output = [
            COLOR.sub("", line["output"])
            for line in _call("GET", f"/project/{pid}/tasks/{task['id']}/output") or []
        ]
        if status in RUNNING or any("PLAY RECAP" in line for line in output):
            break
        time.sleep(1)
    public = _config()["semaphore_url"].rstrip("/")
    return {
        "status": status,
        "output": output,
        "url": f"{public}/project/{pid}/history",
        "task": task["id"],
    }


def result(output):
    """What a `netops` job printed (JSON), or None when it failed."""
    for line in output:
        if found := re.search(r'"outcome\.stdout": (".*")\s*$', line):
            return json.loads(json.loads(found[1]))
    return None


def printed(output, task):
    """What the task named `task` printed with debug: {heading: [line]}, as plain text."""
    text, inside = [], False
    for line in output:
        if line.startswith(("TASK [", "PLAY ")):
            inside = f"[{task}]" in line
        elif inside:
            text.append(line)
    found = re.search(r"\{.*\}", "\n".join(text), re.S)
    said = json.loads(found[0])["msg"] if found else {}
    return "\n\n".join("\n".join([heading, *lines]) for heading, lines in said.items())


def reason(output):
    """Why a `netops` job refused, in its own words, or ""."""
    found = re.search(r"refused: (.*?)(?:\"|\\n|$)", "\n".join(output), re.M)
    return found[1] if found else ""


def digest(output):
    """The plan SHA256 the job printed, or None."""
    found = {m.group(1) for line in output for m in DIGEST.finditer(line)}
    return found.pop() if len(found) == 1 else None
