#!/bin/sh
# This creates and removes only a random, disposable Compose project.
set -eu
cd "$(dirname "$0")/.."
project=netops-refresh-$(openssl rand -hex 6)
LAB_DB_PASSWORD=$(openssl rand -hex 24)
export LAB_DB_PASSWORD
dc() { docker compose -p "$project" -f lab/queue.compose.yml "$@"; }
trap 'dc --profile metrics down --volumes' EXIT
dc up -d --wait --wait-timeout 40 db
port=$(dc port db 5432 | cut -d: -f2)
export LAB_DSN="postgresql://postgres:$LAB_DB_PASSWORD@127.0.0.1:$port/refresh_lab"
python lab/queue_lab.py
if [ "${1:-}" = --metrics ]; then
    dc exec -T db psql -v ON_ERROR_STOP=1 -U postgres -d refresh_lab -v pw="$LAB_DB_PASSWORD" <<'SQL'
CREATE ROLE lab_monitor LOGIN PASSWORD :'pw';
GRANT refresh_monitor TO lab_monitor;
SQL
    output=$(dc run --rm --no-deps metrics)
    printf '%s\n' "$output" | grep 'netops_refresh.*targets=1300i'
fi
