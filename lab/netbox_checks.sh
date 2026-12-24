#!/bin/sh
# Lab only: run checks inside a throwaway NetBox with a database of its own. Touches no installation on this host.
#   sh lab/netbox_checks.sh                         every check
#   sh lab/netbox_checks.sh lab/intent_check.py ... only these
# Needs Docker and about five minutes, most of it one database migration.
set -eu
cd "$(dirname "$0")/.."
[ "$#" -gt 0 ] || set -- lab/intent_check.py lab/endpoints_check.py lab/onboard_check.py lab/ion_check.py lab/compare_check.py lab/follow_check.py lab/events_check.py lab/netdisco_check.py
image() { grep -oE "$1[^ ]*@sha256:[0-9a-f]+" "$2" | head -1; }
postgres=$(image postgres: deploy/compose/services/postgres.yaml) valkey=$(image valkey/valkey: deploy/compose/services/cache.yaml)
[ -n "$postgres" ] && [ -n "$valkey" ] || { echo 'Image names not found in deploy/compose/services' >&2; exit 1; }
name=netops-checks-$$ work=$(mktemp -d)
trap 'docker rm -f "$name-nb" "$name-pg" "$name-cache" > /dev/null 2>&1; docker network rm "$name" > /dev/null 2>&1; rm -rf "$work"' EXIT
trap 'exit 1' INT TERM
word() { openssl rand -hex 32; }
password=$(word)
printf '%s\n' "SECRET_KEY=$(word)" "API_TOKEN_PEPPER_1=$(word)" "DB_PASSWORD=$password" DB_HOST=pg DB_USER=postgres DB_NAME=check \
  REDIS_HOST=cache REDIS_CACHE_HOST=cache REDIS_DATABASE=0 REDIS_CACHE_DATABASE=1 SKIP_SUPERUSER=true 'ALLOWED_HOSTS=*' \
  REPO=/src PYTHONPATH=/src/apps/automation:/src > "$work/env"
echo unused > "$work/token"
chmod 644 "$work/token"
echo '== building NetBox and an empty database'
docker build -q -t netops/netbox:checks -f deploy/compose/netbox/Dockerfile \
  --secret id=company-ca,src=/etc/ssl/certs/ca-certificates.crt . > /dev/null
docker network create "$name" > /dev/null
docker run -d --name "$name-pg" --network "$name" --network-alias pg --tmpfs /var/lib/postgresql -e "POSTGRES_PASSWORD=$password" "$postgres" > /dev/null
docker run -d --name "$name-cache" --network "$name" --network-alias cache "$valkey" > /dev/null
sql() { docker exec "$name-pg" psql -q -U postgres -v ON_ERROR_STOP=1 -c "$1"; }
until docker exec "$name-pg" pg_isready -q -h 127.0.0.1 -U postgres; do sleep 1; done
sql 'CREATE DATABASE "check"'
docker run -d --name "$name-nb" --network "$name" --env-file "$work/env" -v "$PWD:/src:ro" \
  -v "$work/token:/run/secrets/netbox_semaphore_token:ro" --entrypoint sleep netops/netbox:checks infinity > /dev/null
manage() { docker exec -i "$name-nb" /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py "$@"; }
manage migrate --no-input > "$work/log" 2>&1 < /dev/null || { tail -20 "$work/log" >&2; exit 1; }
sql 'ALTER DATABASE "check" RENAME TO migrated'
failed=
for check in "$@"; do
  echo "== $check"
  sql 'DROP DATABASE IF EXISTS "check" WITH (FORCE)'
  if [ "$check" = lab/netdisco_check.py ]; then
    sql 'CREATE DATABASE "check"'
    docker exec -w /src -e PYTHONPATH=/src:/src/packages/inventory "$name-nb" /opt/netbox/venv/bin/python -m lab.netdisco_check \
      "postgresql://postgres:$password@pg/check" > "$work/log" 2>&1 || true
  else
    sql 'CREATE DATABASE "check" TEMPLATE migrated'
    docker exec "$name-cache" valkey-cli -n 1 flushall > /dev/null
    manage shell < "$check" > "$work/log" 2>&1 || true
  fi
  grep -E '^[A-Z ]*PASSED$' "$work/log" || { failed="$failed $check"; grep -v '^ok ' "$work/log" | tail -20; }
done
[ -z "$failed" ] || { echo "FAILED:$failed" >&2; exit 1; }
echo 'NETBOX CHECKS PASSED'
