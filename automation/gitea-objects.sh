#!/bin/sh
# Apply Gitea branch protection from gitops/gitea/branches.yml and make the two teams (tools/gitea.py); automation/access.yml
# names who approves.
#   sh automation/gitea-objects.sh plan            -> every API change + its sha256; review it
#   sh automation/gitea-objects.sh apply SHA256    -> plans again and applies only if the sha256 matches
# Runs in the runner image on the Compose network with the Gitea administrator token
# (state/foundation/admin/gitea-token-admin).
set -eu
cd "$(dirname "$0")/.."
case ${1:-} in
  plan) [ "$#" = 1 ] || exit 2 ;;
  apply) [ "$#" = 2 ] && echo "$2" | grep -Eqx '[a-f0-9]{64}' || { echo 'apply needs the plan sha256' >&2; exit 2; } ;;
  *) echo 'Usage: sh automation/gitea-objects.sh plan | apply SHA256' >&2; exit 2 ;;
esac
env_file=state/foundation/compose.env
token=state/foundation/admin/gitea-token-admin
[ -s "$env_file" ] && [ -s "$token" ] || { echo 'Run automation/foundation.sh init/up first.' >&2; exit 1; }
# Docker would create a missing mount source as a directory.
[ -f automation/access.yml ] || { echo 'automation/access.yml is missing; run sh setup.sh or restore it.' >&2; exit 1; }
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$env_file")
umask 077
secrets=$(mktemp)
trap 'rm -f "$secrets"' EXIT
printf 'GITEA_TOKEN=%s\n' "$(cat "$token")" > "$secrets"
# As the calling user, who may be the only one able to read access.yml; only the files tools.gitea reads are mounted.
docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml run --rm --no-deps -T \
  --user "$(id -u):$(id -g)" \
  -v "$PWD/tools/access.py:/repo/tools/access.py:ro" \
  -v "$PWD/tools/gitea.py:/repo/tools/gitea.py:ro" \
  -v "$PWD/automation/access.yml:/repo/automation/access.yml:ro" \
  -v "$PWD/gitops/gitea/branches.yml:/repo/gitops/gitea/branches.yml:ro" \
  -w /repo -e PYTHONPATH=/repo -e NETOPS_GITEA=http://gitea:3000 \
  --env-from-file "$secrets" --entrypoint python runner -m tools.gitea "$@"
