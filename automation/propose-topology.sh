#!/bin/sh
# Dedicated, clean, disposable clone; bot may push only the proposal branch.
set -eu
: "${NETDISCO_DSN:?}"
branch=automation/netdisco-topology
git fetch origin main
git switch -c "$branch" origin/main
mkdir -p topology
netops --inventory inventory/devices.yml neighbors > topology/observed.yml
netops --inventory inventory/devices.yml diagram topology/observed.yml topology/layout.yml > topology/observed.mmd
git add topology/observed.yml topology/observed.mmd
if git diff --cached --quiet; then exit 0; fi
git commit -m 'Propose observed Netdisco topology'
git push origin "HEAD:refs/heads/$branch"
