"""Lab only, in a disposable guest right after `sh setup.sh install`: python -m lab.ci_check

What does code find that nobody has reviewed? The check runner runs it as soon as somebody pushes it (services/ci.yaml). Here it
looks for the token the runner registers with and for something the run before it left, and tries to change the image, to reach
every other container of the platform by its name and its address, and to write to the repository. It runs twice; its log is in
Gitea. This says nothing about the addresses this server itself reaches: those are open to it.
"""

import base64
import json
import secrets
import time

from lab import release_review
from tools.setup.services import BLUEPRINT, compose, gitea, run

# The first lines after `set` show that the way of looking works.
LOOK = r"""
name: lab
on: [push]
permissions: {contents: read}
jobs:
  look:
    runs-on: netops-ci
    timeout-minutes: 10
    steps:
      - name: Look around
        env:
          OTHERS: "@OTHERS@"
          TOKEN: ${{ gitea.token }}
          REPO: ${{ gitea.repository }}
          REF: ${{ gitea.ref }}
        run: |
          set +e
          bad=0
          found() { echo "FOUND: $*"; bad=1; }
          opens() { timeout 3 bash -c "</dev/tcp/$1/$2" 2> /dev/null; }
          reads() { tr '\0' '\n' 2> /dev/null < "$1" | grep -q "$2"; }
          git() { command git -c http.extraHeader="Authorization: token $TOKEN" "$@"; }
          opens gitea 3000 || found 'no way to Gitea'
          reads "/proc/$$/environ" '^NETOPS_GITEA=' || found 'not even an environment of its own'
          git init -q . && git fetch -q "$NETOPS_GITEA/$REPO.git" "$REF" || found 'no way to read the repository'

          for process in /proc/[0-9]*/environ; do
            if reads "$process" REGISTRATION_TOKEN; then found "the registration token in $process"; fi
          done
          for place in /data /tmp /dev/shm; do
            [ ! -e "$place/lab" ] || found "what the last run left in $place"
            touch "$place/lab"
          done
          ! touch /usr/local/bin/lab 2> /dev/null || found 'the image can be changed'
          for other in $OTHERS; do
            ! opens "${other%/*}" "${other#*/}" || found "$other answers"
          done
          ! git push -q "$NETOPS_GITEA/$REPO.git" FETCH_HEAD:refs/heads/lab-by-a-job 2> /dev/null || found 'it can push'
          exit $bad
"""


def others():
    """NAME/PORT and ADDRESS/PORT of every other container of the platform."""
    listed = json.loads(run("docker", "inspect", *compose("ps", "-q").split()))
    for each in listed:
        name = each["Config"]["Labels"]["com.docker.compose.service"]
        if name in ("ci", "gitea"):
            continue
        for port in each["Config"].get("ExposedPorts") or {}:
            number, protocol = port.split("/")
            for network in each["NetworkSettings"]["Networks"].values():
                if protocol == "tcp" and network["IPAddress"]:
                    yield from (f"{name}/{number}", f"{network['IPAddress']}/{number}")


def main():
    api, repo, branch = gitea(), f"/repos/{BLUEPRINT}", "lab-" + secrets.token_hex(3)
    there = sorted(set(others()))
    print(f"looking for {len(there)} names and addresses: {' '.join(there)}")
    usual, look = ".gitea/workflows/validate.yml", ".gitea/workflows/lab.yml"
    sha = api.call("GET", f"{repo}/contents/{usual}?ref=main")["sha"]
    text = base64.b64encode(LOOK.replace("@OTHERS@", " ".join(there)).encode()).decode()
    body = {"branch": "main", "new_branch": branch, "message": "Lab"}
    body["files"] = [
        {"operation": "delete", "path": usual, "sha": sha},
        {"operation": "create", "path": look, "content": text},
    ]
    try:
        for number in (1, 2):
            commit = api.call("POST", f"{repo}/contents", body)["commit"]["sha"]
            body = {
                "branch": branch,
                "message": "Lab, again",
                "files": [{"operation": "create", "path": "again", "content": ""}],
            }
            state, end = "", time.monotonic() + 1500  # the checks of the installation come first
            while state not in ("success", "failure", "error"):
                if time.monotonic() > end:
                    raise SystemExit(f"FAIL run {number} did not end in 25 minutes")
                time.sleep(2)
                state = (api.call("GET", f"{repo}/commits/{commit}/status") or {}).get("state", "")
            if state != "success":
                raise SystemExit(
                    f"FAIL run {number} found something: see its log, Actions of {BLUEPRINT} in Gitea"
                )
            print(f"ok   run {number} found nothing", flush=True)
    finally:
        api.call("DELETE", f"{repo}/branches/{branch}", missing=True)
    print("CI PASSED")


if __name__ == "__main__":
    release_review.guard()
    main()
