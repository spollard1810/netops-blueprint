#!/bin/sh
# Create or update Semaphore projects, templates and schedules from gitops/semaphore (OpenTofu).
#   sh automation/semaphore-objects.sh plan            -> saved plan + its sha256; review the printed diff
#   sh automation/semaphore-objects.sh apply SHA256    -> applies exactly that saved plan
# Runs OpenTofu in a container on the Compose network; state is kept in Postgres database `tofu`.
# Reads: state/foundation/compose.env (TOFU_DB, project name), state/foundation/admin/semaphore-token,
# optional state/gitops/setup.tfvars.json (written by setup.sh) and semaphore.tfvars (your settings; no secrets).
# Project membership comes from automation/access.yml: `plan` validates it (tools.access, in the runner image) and
# refuses while a project has a member that file does not list (remove the member in the UI, or list them in Git).
set -eu
cd "$(dirname "$0")/.."
# Logins for the services on this server must never go through a company proxy.
export no_proxy="127.0.0.1,localhost${no_proxy:+,$no_proxy}" NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"
TOFU_IMAGE=ghcr.io/opentofu/opentofu:1.13.12@sha256:3e0947935fed2fbb8c996e9b299634bb38975b210d53b0bacc7a31dd3db5dd73
env_file=state/foundation/compose.env
token_file=state/foundation/admin/semaphore-token
work=state/gitops/semaphore
plan=$work/semaphore.plan
case ${1:-} in
  plan) [ "$#" = 1 ] || exit 2 ;;
  apply) [ "$#" = 2 ] && echo "$2" | grep -Eqx '[a-f0-9]{64}' || { echo 'apply needs the plan sha256' >&2; exit 2; } ;;
  *) echo 'Usage: sh automation/semaphore-objects.sh plan | apply SHA256' >&2; exit 2 ;;
esac
[ -s "$env_file" ] && [ -s "$token_file" ] || { echo 'Run automation/foundation.sh init/up first.' >&2; exit 1; }
value() { sed -n "s/^$1=//p" "$env_file"; }
project=$(value COMPOSE_PROJECT_NAME)
umask 077
mkdir -p "$work"
secrets=$(mktemp)
trap 'rm -f "$secrets"' EXIT
printf 'PG_CONN_STR=postgres://tofu:%s@postgres:5432/tofu?sslmode=disable\nSEMAPHOREUI_API_TOKEN=%s\n' \
  "$(value TOFU_DB)" "$(cat "$token_file")" > "$secrets"
tofu() {
  docker run --rm --network "${project}_default" --env-file "$secrets" \
    -e SEMAPHOREUI_HOSTNAME=semaphore -e SEMAPHOREUI_PORT=3000 -e SEMAPHOREUI_PROTOCOL=http \
    -e "HTTPS_PROXY=$(value NETOPS_PROXY)" -e "NO_PROXY=$(value NETOPS_NO_PROXY)" \
    -e SSL_CERT_FILE=/ca.crt -v /etc/ssl/certs/ca-certificates.crt:/ca.crt:ro \
    -e TF_DATA_DIR=/work/.terraform -e TF_IN_AUTOMATION=1 \
    -v "$PWD:/repo:ro" -v "$PWD/$work:/work" -w /repo/gitops/semaphore \
    --user "$(id -u):$(id -g)" "$TOFU_IMAGE" "$@"
}
vars=
[ ! -f state/gitops/setup.tfvars.json ] || { cp state/gitops/setup.tfvars.json "$work/"; vars=-var-file=/work/setup.tfvars.json; }
[ ! -f state/gitops/semaphore.tfvars ] || { cp state/gitops/semaphore.tfvars "$work/site.tfvars"; vars="$vars -var-file=/work/site.tfvars"; }
tofu init -input=false -lockfile=readonly >/dev/null
access() {
  docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml run --rm --no-deps -T \
    -v "$PWD:/repo:ro" -w /repo -e PYTHONPATH=/repo --entrypoint python runner -m tools.access "$@"
}
case $1 in
  plan)
    access check
    access members | python3 -c '
import json, sys, urllib.request
expected = json.load(sys.stdin)
token = open(sys.argv[1]).read().strip()
def get(path):
    request = urllib.request.Request("http://127.0.0.1:3001/api" + path, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(request) as response:
        return json.load(response)
me = get("/user")["username"].lower()  # the token owner created the projects and stays their owner
extra = []
for project in get("/projects"):
    listed = {account.lower() for account in expected.get(project["name"], {})}
    for user in get("/project/%d/users" % project["id"]):
        if user["username"].lower() not in listed | {me}:
            extra.append("%s: %s (%s)" % (project["name"], user["username"], user["role"]))
if extra:
    sys.exit("Members not listed in automation/access.yml (remove them in Semaphore or add them in Git):\n  "
             + "\n  ".join(extra))
' "$token_file"
    # shellcheck disable=SC2086
    tofu plan -input=false -no-color -out=/work/semaphore.plan $vars
    echo "Plan sha256: $(sha256sum "$plan" | cut -d' ' -f1)"
    echo "Apply after review: sh automation/semaphore-objects.sh apply <that sha256>" ;;
  apply)
    [ -f "$plan" ] || { echo 'No saved plan; run plan first.' >&2; exit 1; }
    [ "$(sha256sum "$plan" | cut -d' ' -f1)" = "$2" ] || { echo 'Plan changed since review; plan again.' >&2; exit 1; }
    tofu apply -input=false -no-color /work/semaphore.plan
    rm -f "$plan" ;;
esac
