#!/bin/sh
# Dedicated, clean, disposable clone; bot may push only the proposal branch.
set -eu
: "${NETDISCO_DSN:?}"
site=${1:?pass a reviewed site slug}
case "$site" in ''|*[!a-z0-9_-]*|-*) exit 2 ;; esac
branch=automation/netdisco-topology-$site
git fetch origin main
git switch -c "$branch" origin/main
root=topology/$site
netops --inventory inventory/devices.yml neighbors --site "$site" > "$root/observed.yml"
sh automation/render-site.sh inventory/devices.yml "$root"
git add "$root/observed.yml" "$root/observed.mmd" "$root/observed.png" "$root/observed.sha256"
if git diff --cached --quiet; then exit 0; fi
git commit -m 'Propose observed Netdisco topology'
git push origin "HEAD:refs/heads/$branch"
