#!/bin/sh
# Start of the CI container (Dockerfile): one job, then the end, and Docker starts it again (services/ci.yaml).
# This script is root, as tini is: both have the registration token in their environment, where a job, which is `ci`, cannot
# look.
set -eu
began=$(date +%s)
stopped=
trap stopped=yes TERM # tini tells the runner as well, and that tells Gitea that its job has ended
as_ci() { setpriv --reuid=ci --regid=ci --clear-groups -- "$@"; }
# uv writes to its cache, so a job gets a copy of the image's.
as_ci mkdir -p "$HOME/.cache"
as_ci cp -R /opt/netops/cache "$HOME/.cache/uv"
# The runner's own start script: registers for one job, forgets the token, and becomes the runner. When Gitea refuses it,
# everything ends here.
as_ci run.sh
# Docker waits longer before every start, up to a minute, when a container ran for less than ten seconds.
left=$((began + 11 - $(date +%s)))
[ -n "$stopped" ] || [ "$left" -le 0 ] || sleep "$left"
