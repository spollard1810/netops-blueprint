#!/bin/sh
# Dedicated, fresh PoC only. No remote Docker, account import, schedules or volume deletion.
set -eu
cd "$(dirname "$0")/.."
umask 077
state=state/foundation
file=$state/compose.env
case ${1:-} in
  init|up|status|stop) [ "$#" = 1 ] || exit 2 ;;
  admin) [ "$#" = 2 ] || exit 2 ;;
  *) echo 'Usage: sh automation/foundation.sh init|up|status|stop|admin {gitea|netbox|netdisco}' >&2; exit 2 ;;
esac
fail() { echo "$*" >&2; exit 1; }
# Shell values override --env-file in Compose. Never inherit another install's credentials or profiles.
unset COMPOSE_PROFILES COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES COMPOSE_FILE PG_ADMIN NB_DB GIT_DB ND_DB \
  TRACKER_DB KC_DB_PASS CACHE_PASS NB_SECRET NB_PEPPER KC_ADMIN NB_HOSTS GITEA_URL OKTA_CERT OKTA_SSO_URL SSO_HOST \
  CLUSTER_NETWORK BACKUP_REMOTE AGE_RECIPIENTS
[ -z "${DOCKER_HOST:-}" ] || fail 'Unset DOCKER_HOST and select a local Docker context.'
endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
case "$endpoint" in unix://*|npipe://*) ;; *) fail 'Use a local Docker engine on the dedicated PoC host.' ;; esac
docker info --format '{{.OSType}}' | grep -qx linux || fail 'Linux containers required.'
manifest=deploy/compose/compose.yaml
if [ -f deploy/compose/offline.yaml ]; then manifest=deploy/compose/offline.yaml; fi
dc() {
  if [ -f state/installing ]; then set -- -f deploy/appliance/observations.yaml "$@"; fi
  # Docker-only hosts with AWX in k3d: attach services to the cluster network (deploy/compose/cluster.yaml).
  if grep -q '^CLUSTER_NETWORK=' "$file"; then set -- -f deploy/compose/cluster.yaml "$@"; fi
  docker compose -p "$project" --env-file "$file" -f "$manifest" "$@"
}
case "$1" in init|up|status) command -v curl >/dev/null || fail 'Install curl first.' ;; esac
if [ "$1" = init ]; then
  [ ! -e "$state" ] || fail 'Foundation already initialized. Use up, not init.'
  existing=$(docker ps -aq --filter 'name=^/netops-poc-')
  volumes=$(docker volume ls -q --filter 'name=^netops-poc[-_]')
  [ -z "$existing$volumes" ] || fail 'Existing netops-poc resources found. Restore the original state; do not regenerate keys.'
  command -v openssl >/dev/null || fail 'Install OpenSSL first.'
  id=$(openssl rand -hex 8)
  mkdir -p state
  mkdir "$state"
  (cd "$state" && sh ../../deploy/compose/generate-env.sh)
  printf 'COMPOSE_PROJECT_NAME=netops-poc-%s\nCOMPOSE_PROFILES=git,netbox,netdisco,health\n' "$id" >> "$state/.env"
  mv "$state/.env" "$file"
  echo "Escrow $file privately. On interruption use up, never regenerate it."
fi
[ -f "$file" ] || fail 'Missing foundation settings. Use init only on a fresh host.'
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$file")
services="postgres cache netbox worker gitea nd-web nd-backend health"
# Oxidized joins only when its profile is enabled (it needs reviewed targets in the inventory file).
if sed -n 's/^COMPOSE_PROFILES=//p' "$file" | tr ',' '\n' | grep -qx oxidized; then services="$services oxidized"; fi
[ "${#project}" -eq 27 ] && echo "$project" | grep -Eq '^netops-poc-[a-f0-9]{16}$' || fail 'Invalid PoC project ID. Restore the original settings.'
case "$1" in
  stop) dc stop; exit ;;
  admin)
    case "$2" in
      gitea) dc exec --user git gitea gitea admin user create --username bootstrap --email admin@example.org --admin --random-password ;;
      netbox) dc exec netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py createsuperuser ;;
      netdisco) dc exec nd-backend /home/netdisco/bin/netdisco-deploy ;;
      *) fail 'Choose gitea, netbox or netdisco.' ;;
    esac
    exit ;;
  init|up)
    if [ -f "$state/initialized" ]; then
      for volume in pg git media valkey; do
        docker volume inspect "${project}_$volume" >/dev/null || fail "Volume $volume missing. Restore before restarting."
      done
    fi
    dc config -q
    # shellcheck disable=SC2086
    dc up -d --wait --wait-timeout 600 $services
    touch "$state/initialized" ;;
esac
dc ps -a
running=$(dc ps --services --status running)
for service in $services; do
  echo "$running" | grep -qx "$service" || fail "$service isn't running."
done
probe() {
  curl --noproxy '*' -fsS --connect-timeout 2 --max-time 5 --retry 15 --retry-delay 2 \
    --retry-connrefused --retry-all-errors "http://127.0.0.1:$1" >/dev/null
}
probe 8081/login/
probe 3000/api/healthz
probe 5000/health
probe 8083/health
printf '%s\n' 'Local endpoints responding:' 'NetBox http://127.0.0.1:8081/' 'Gitea http://localhost:3000/' \
  'Netdisco http://127.0.0.1:5000/' 'Gatus http://127.0.0.1:8083/'
