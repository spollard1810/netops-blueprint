#!/bin/sh
# One-time plumbing for change review and NetBox config diff; safe to run again (tools/review_setup.py):
# observed-state repository, Oxidized's deploy key and OBSERVED_REMOTE, the read-only reader account and its token,
# the Actions secret for the change-review workflow, NetBox's "Observed state" data source and the
# netbox-config-diff platform settings (gitops/config-diff/platforms.yml).
#   sh automation/review-setup.sh
# Then `sh automation/foundation.sh up` (Oxidized picks up OBSERVED_REMOTE and the key) and
# `sh automation/gitea-objects.sh plan` (branch protection).
# Reads: state/foundation/compose.env, state/foundation/admin/gitea-token-admin, state/foundation/admin/netbox-token.
set -eu
cd "$(dirname "$0")/.."
env_file=state/foundation/compose.env
for file in "$env_file" state/foundation/admin/gitea-token-admin state/foundation/admin/netbox-token; do
  [ -s "$file" ] || { echo "Missing $file. Run automation/foundation.sh init/up first." >&2; exit 1; }
done
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$env_file")
umask 077
secrets=$(mktemp)
trap 'rm -f "$secrets"' EXIT
printf 'GITEA_TOKEN=%s\nNETBOX_TOKEN=%s\n' "$(cat state/foundation/admin/gitea-token-admin)" \
  "$(cat state/foundation/admin/netbox-token)" > "$secrets"
docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml run --rm --no-deps -T \
  --user "$(id -u):$(id -g)" -v "$PWD:/repo" -w /repo -e PYTHONPATH=/repo -e HOME=/tmp \
  -e NETOPS_GITEA=http://gitea:3000 -e NETBOX_INTERNAL=http://netbox:8080 --env-from-file "$secrets" \
  --entrypoint python runner -m tools.review_setup
