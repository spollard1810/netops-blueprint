#!/bin/sh
# Apply the configuration standard's NetBox objects from standards/ (tools/standards.py): config template,
# platform assignment, netbox-config-diff platform settings, config contexts and their profile. Content comes from the
# "Standards" data source (this repository, main), so merge first, then:
#   sh automation/standards-objects.sh plan            -> every API change + its sha256; review it
#   sh automation/standards-objects.sh apply SHA256    -> plans again and applies only if the sha256 matches
# Some things can only be made after others: repeat both until nothing is planned. `sh setup.sh apply` does.
# Runs in the runner image on the Compose network with the NetBox token in state/foundation/admin/netbox-token.
set -eu
cd "$(dirname "$0")/.."
case ${1:-} in
  plan) [ "$#" = 1 ] || exit 2 ;;
  apply) [ "$#" = 2 ] && echo "$2" | grep -Eqx '[a-f0-9]{64}' || { echo 'apply needs the plan sha256' >&2; exit 2; } ;;
  *) echo 'Usage: sh automation/standards-objects.sh plan | apply SHA256' >&2; exit 2 ;;
esac
env_file=state/foundation/compose.env
token=state/foundation/admin/netbox-token
[ -s "$env_file" ] && [ -s "$token" ] || { echo 'Run automation/foundation.sh init/up first.' >&2; exit 1; }
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$env_file")
umask 077
secrets=$(mktemp)
trap 'rm -f "$secrets"' EXIT
printf 'NETBOX_TOKEN=%s\n' "$(cat "$token")" > "$secrets"
docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml run --rm --no-deps -T \
  --user semaphore -v "$PWD:/repo:ro" -w /repo -e PYTHONPATH=/repo -e NETBOX_INTERNAL=http://netbox:8080 \
  --env-from-file "$secrets" --entrypoint python runner -m tools.standards "$@"
