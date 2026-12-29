#!/bin/sh
# Start of a runner container (Dockerfile): take one job, end, and let Docker start the container again (restart policy in
# deploy/compose/services/runner.yaml). The image is read-only and everything else a job writes to is in memory, so the next
# job finds nothing of this one: no files, no processes, no SSH host keys.
# Semaphore's own setting for this, SEMAPHORE_RUNNER_ONE_OFF, does not end the runner in v2.20.26: it looks for a finished
# job in a list from which finished jobs have just been removed. So the runner's own messages say when to end.
set -eu
began=$(date +%s)
messages=/tmp/runner
mkfifo -m 600 "$messages" # a job runs as another user and must not read or write here
runner-wrapper > "$messages" 2>&1 &
open=0 ended=
while [ -z "$ended" ] && IFS= read -r line; do
  printf '%s\n' "$line"
  case $line in
    # Rarely Semaphore gives a runner two jobs at the same moment: both are finished here.
    *'msg="Task enqueued"'*) open=$((open + 1)) ;;
    # Semaphore has the result and every line of the job.
    *'msg="Task removed from running list"'*)
      open=$((open - 1))
      [ "$open" -gt 0 ] || ended=yes ;;
    # Somebody deleted this runner in Semaphore, or an older database came back: it registers again at the next start.
    *'Runner not found'*) rm -f "$SEMAPHORE_RUNNER_TOKEN_FILE"; ended=yes ;;
  esac
done < "$messages"
[ -n "$ended" ] || exit 1 # the runner ended without a job
kill -9 -1 2> /dev/null || true # what the job left running
# Docker waits longer before every restart, up to a minute, when a container ran for less than ten seconds.
left=$((began + 11 - $(date +%s)))
[ "$left" -le 0 ] || sleep "$left"
