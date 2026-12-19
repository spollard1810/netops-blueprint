#!/bin/sh
# Back up every service database (deploy/compose/postgres/databases) to an off-host Restic repository.
# Restic checks pg_dump's exit status, unlike a plain pipe. Run from the platform host (netops-backup.timer).
set -eu
: "${RESTIC_REPOSITORY:?set an initialized off-host repository}"
: "${RESTIC_PASSWORD_FILE:?set the protected password file path}"
cd "$(dirname "$0")/.."
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' state/foundation/compose.env)
awk '$1 == "database" {print $2}' deploy/compose/postgres/databases | while read -r db; do
    restic backup --tag netops-pg --tag "$db" --stdin-filename "$db.dump" --stdin-from-command -- \
        docker compose -p "$project" --env-file state/foundation/compose.env -f deploy/compose/compose.yaml \
        exec -T postgres pg_dump -U postgres -Fc -Z0 "$db"
done
