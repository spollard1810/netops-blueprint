#!/bin/sh
# Create or update Semaphore projects, templates and schedules from gitops/semaphore (OpenTofu).
#   sh automation/semaphore-objects.sh plan            -> saved plan + its sha256; review the printed diff. No sha256: nothing to do
#   sh automation/semaphore-objects.sh apply SHA256    -> applies exactly that saved plan, then looks whether Semaphore has it
# Runs OpenTofu in a container on the Compose networks; state is kept in Postgres database `tofu`.
# Reads: state/foundation/compose.env (TOFU_DB, project name), state/foundation/admin/semaphore-token,
# optional state/gitops/setup.tfvars.json (written by setup.sh) and semaphore.tfvars (your settings; no secrets).
# Project membership comes from automation/access.yml (tools.access, in the runner image). A member it no longer lists is
# removed; the account stays. Named, and in nobody's way: a listed name without an account in Semaphore, and a member
# somebody added in Semaphore, who stays.
set -eu
cd "$(dirname "$0")/.."
# Logins for the services on this server must never go through a company proxy.
export no_proxy="127.0.0.1,localhost${no_proxy:+,$no_proxy}" NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"
TOFU_IMAGE=ghcr.io/opentofu/opentofu:1.13.13@sha256:d81dd6c4c57a513130c322e491ee88aa0524ff210e84a0b2f117f36f789bcf5a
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
# PostgreSQL and Semaphore are on the network `data`, which leads nowhere else; `default` leads to the registry of the provider.
# Joined one after the other: `docker run` takes a second network only from Docker 25 on.
tofu() {
  id=$(docker create --rm --network "${project}_data" --env-file "$secrets" \
    -e SEMAPHOREUI_HOSTNAME=semaphore -e SEMAPHOREUI_PORT=3000 -e SEMAPHOREUI_PROTOCOL=http \
    -e "HTTPS_PROXY=$(value NETOPS_PROXY)" -e "NO_PROXY=$(value NETOPS_NO_PROXY)" \
    -e SSL_CERT_FILE=/ca.crt -v /etc/ssl/certs/ca-certificates.crt:/ca.crt:ro \
    -e TF_DATA_DIR=/work/.terraform -e TF_IN_AUTOMATION=1 \
    -v "$PWD:/repo:ro" -v "$PWD/$work:/work" -w /repo/gitops/semaphore \
    --user "$(id -u):$(id -g)" "$TOFU_IMAGE" "$@")
  docker network connect "${project}_default" "$id" || { docker rm "$id" > /dev/null; return 1; }
  docker start -a "$id"
}
vars=-var-file=/work/accounts.tfvars.json
[ ! -f state/gitops/setup.tfvars.json ] || { cp state/gitops/setup.tfvars.json "$work/"; vars="$vars -var-file=/work/setup.tfvars.json"; }
[ ! -f state/gitops/semaphore.tfvars ] || { cp state/gitops/semaphore.tfvars "$work/site.tfvars"; vars="$vars -var-file=/work/site.tfvars"; }
tofu init -input=false -lockfile=readonly >/dev/null
# As the calling user, who may be the only one able to read access.yml; only the files tools.access reads are mounted.
access() {
  docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml run --rm --no-deps -T \
    --user "$(id -u):$(id -g)" \
    -v "$PWD/tools/access.py:/repo/tools/access.py:ro" \
    -v "$PWD/automation/access.yml:/repo/automation/access.yml:ro" -v "$PWD/$work:/work" \
    -w /repo -e PYTHONPATH=/repo --entrypoint python runner -m tools.access "$@"
}
case $1 in
  plan)
    # Docker would create a missing mount source as a directory.
    [ -f automation/access.yml ] || { echo 'automation/access.yml is missing; run sh setup.sh or restore it.' >&2; exit 1; }
    access check
    tofu show -json | python3 -c '
import json, sys, urllib.request
state = json.load(sys.stdin)
token = open(sys.argv[1]).read().strip()
def get(path):
    request = urllib.request.Request("http://127.0.0.1:3001/api" + path, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(request) as response:
        return json.load(response)
projects = get("/projects")
for project in projects:
    for kind in "users", "templates", "schedules":
        project[kind] = get("/project/%d/%s" % (project["id"], kind))
json.dump({"state": state, "me": get("/user")["username"], "users": get("/users"), "projects": projects}, sys.stdout)
' "$token_file" | access accounts /work
    # What somebody deleted in Semaphore: the provider would stop at it. Forgotten here, it is planned again.
    while IFS= read -r address; do tofu state rm "$address" >/dev/null; done < "$work/gone"
    # Who has another account under the same name: the old one's membership is put aside, and the plan ends it.
    while read -r address aside; do tofu state mv "$address" "$aside" >/dev/null; done < "$work/moved"
    code=0
    # shellcheck disable=SC2086
    tofu plan -input=false -no-color -detailed-exitcode -out=/work/semaphore.plan $vars || code=$?
    case $code in
      0) ;;
      2)
        echo "Plan sha256: $(sha256sum "$plan" | cut -d' ' -f1)"
        echo "Apply after review: sh automation/semaphore-objects.sh apply <that sha256>" ;;
      *) exit "$code" ;;
    esac ;;
  apply)
    [ -f "$plan" ] || { echo 'No saved plan; run plan first.' >&2; exit 1; }
    [ "$(sha256sum "$plan" | cut -d' ' -f1)" = "$2" ] || { echo 'Plan changed since review; plan again.' >&2; exit 1; }
    tofu apply -input=false -no-color /work/semaphore.plan
    rm -f "$plan"
    # Semaphore must have now what was applied. The provider is made for older versions of it (gitops/README.md).
    # shellcheck disable=SC2086
    tofu plan -input=false -no-color -detailed-exitcode $vars > "$work/after.txt" || {
      echo "Applied, but a plan right after it still finds something to do, which must not be: $work/after.txt" >&2
      exit 1
    } ;;
esac
