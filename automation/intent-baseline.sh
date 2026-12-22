#!/bin/sh
# Baseline for NetBox intent (tools/intent_baseline.py): what the listed switches have today (their pushed
# sections, from the observed-state repository) is written into a NEW NetBox branch. Nothing reaches main or a switch
# until someone reviews the branch (Branch preview: nothing to send) and merges it.
#   sh automation/intent-baseline.sh BRANCH DEVICE...     e.g. baseline-lab lab-sw1 lab-sw2 lab-core1
# Runs in the runner image on the Compose network with the NetBox token in state/foundation/admin/netbox-token and the
# read-only observed-state token in state/foundation/admin/gitea-token-observed.
set -eu
cd "$(dirname "$0")/.."
[ "$#" -ge 2 ] || { echo 'Usage: sh automation/intent-baseline.sh BRANCH DEVICE...' >&2; exit 2; }
env_file=state/foundation/compose.env
admin=state/foundation/admin
[ -s "$env_file" ] && [ -s "$admin/netbox-token" ] && [ -s "$admin/gitea-token-observed" ] ||
  { echo 'Run automation/foundation.sh up and automation/review-setup.sh first.' >&2; exit 1; }
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$env_file")
umask 077
secrets=$(mktemp)
trap 'rm -f "$secrets"' EXIT
printf 'NETBOX_TOKEN=%s\nGITEA_TOKEN=%s\n' "$(cat "$admin/netbox-token")" "$(cat "$admin/gitea-token-observed")" > "$secrets"
docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml run --rm --no-deps -T \
  -v "$PWD:/repo:ro" -w /repo -e PYTHONPATH=/repo -e NETBOX_INTERNAL=http://netbox:8080 \
  -e GITEA_INTERNAL=http://gitea:3000 -e NETOPS_STANDARDS_DIR=/repo/standards \
  --env-from-file "$secrets" --entrypoint python runner -m tools.intent_baseline "$@"
