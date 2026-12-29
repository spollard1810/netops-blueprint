"""Start the push job (catalog job `intent`) in Semaphore and wait for it; used by the Plan and Push scripts.

NetBox signs in to Semaphore as the service account `netbox` (automation/access.yml `services`), a task runner
in both projects; the token is a file mounted into the container `scripts` (PLUGINS_CONFIG semaphore_token_file).
Who pressed the button is decided by NetBox permissions on the scripts (gitops/netbox/access.yml) and recorded
in the task message and the NetBox job. Semaphore keeps the run history.
"""

import http.client
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from django.conf import settings

QUEUED = ("waiting", "starting", "waiting_confirmation")
RUNNING = (*QUEUED, "running")
UNKNOWN = "started, but Semaphore does not answer, so nobody knows how it went"
PATIENCE = (5, 10, 20, 30)  # seconds to wait before asking again
COLOR = re.compile(r"\x1b\[[0-9;]*m")


class NoAnswer(RuntimeError):
    """Nobody knows whether Semaphore did what it was asked."""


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
        problem = NoAnswer if error.code >= 500 else RuntimeError
        raise problem(f"Semaphore {method} {path}: HTTP {error.code}") from None
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise NoAnswer(f"Semaphore does not answer: {error or type(error).__name__}") from None


def run(project, template, answers, message, timeout=900):
    """Run one task template with survey answers; return {status, output lines, url, task}. A task that did not start in time
    is cancelled; one that is already at work is left alone and its status is `running`. It is `UNKNOWN` when Semaphore stopped
    answering after the start: the task goes on without us."""
    pid = next((p["id"] for p in _call("GET", "/projects") if p["name"] == project), None)
    if pid is None:
        raise RuntimeError(f"Semaphore project {project!r} is not visible to the netbox account")
    tid = next(
        (t["id"] for t in _call("GET", f"/project/{pid}/templates") if t["name"] == template), None
    )
    if tid is None:
        raise RuntimeError(f"Semaphore template {template!r} not found in {project!r}")
    url = f"{_config()['semaphore_url'].rstrip('/')}/project/{pid}/history"
    try:
        task = _call(
            "POST",
            f"/project/{pid}/tasks",
            {"template_id": tid, "environment": json.dumps(answers), "message": message[:250]},
        )
    except NoAnswer as error:
        raise NoAnswer(
            f"{error}. The job may run all the same: look at {url} before you try again"
        ) from None
    found = {"output": [], "url": url, "task": task["id"]}
    try:
        return found | _follow(f"/project/{pid}/tasks/{task['id']}", task["status"], timeout)
    except RuntimeError:
        return found | {"status": UNKNOWN}


def _patiently(path):
    for wait in PATIENCE:
        try:
            return _call("GET", path)
        except RuntimeError:
            time.sleep(wait)
    return _call("GET", path)


def _follow(task, status, timeout):
    deadline = time.monotonic() + timeout
    while status in RUNNING and time.monotonic() < deadline:
        time.sleep(3)
        status = _patiently(task)["status"]
    if status in QUEUED:
        # Nobody waits for it any more, so it must not start later.
        _call("POST", f"{task}/stop", {"force": True})
        status = f"cancelled: not started within {timeout} s, other jobs were running"
    # Semaphore writes the last lines a moment after it has called the task finished.
    for _ in range(10):
        output = [COLOR.sub("", line["output"]) for line in _patiently(f"{task}/output") or []]
        if status in RUNNING or any("PLAY RECAP" in line for line in output):
            break
        time.sleep(1)
    return {"status": status, "output": output}


def result(output):
    """What a `netops` job printed (JSON), or None when it failed."""
    for line in output:
        if found := re.search(r'"outcome\.stdout": (".*")\s*$', line):
            return json.loads(json.loads(found[1]))
    return None


def said(output, task):
    """What the task named `task` printed with debug, or {}."""
    text, inside = [], False
    for line in output:
        if line.startswith(("TASK [", "PLAY ")):
            inside = f"[{task}]" in line
        elif inside:
            text.append(line)
    found = re.search(r"\{.*\}", "\n".join(text), re.S)
    return json.loads(found[0])["msg"] if found else {}


def printed(output, task):
    """The same as plain text, for {heading: [line]}."""
    return "\n\n".join("\n".join([heading, *lines]) for heading, lines in said(output, task).items())


def reason(output):
    """Why a `netops` job refused, in its own words, or ""."""
    found = re.search(r"refused: (.*?)(?:\"|\\n|$)", "\n".join(output), re.M)
    return found[1] if found else ""


def unsaved(output):
    """The switches a push changed and did not save, each with what somebody else typed there meanwhile (_persist.yml)."""
    return re.findall(r"not saved: (.*?)(?:\"|\\n|$)", "\n".join(output), re.M)
