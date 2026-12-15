#!/bin/sh
# Run from the trusted Ubuntu host. Restic checks pg_dump exit status, unlike a plain pipe.
set -eu
: "${RESTIC_REPOSITORY:?set an initialized off-host repository}"
: "${RESTIC_PASSWORD_FILE:?set the protected password file path}"
cd "$(dirname "$0")/../deploy/compose"
env_file=${COMPOSE_ENV_FILE:-/etc/netops/compose.env}
for db in netbox netdisco gitea keycloak; do
    restic backup --tag netops-pg --tag "$db" --stdin-filename "$db.dump" --stdin-from-command -- \
        docker compose --env-file "$env_file" exec -T postgres pg_dump -U postgres -Fc -Z0 "$db"
done
