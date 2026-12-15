#!/bin/sh
set -eu
for app in netbox gitea netdisco keycloak tracker; do
  case "$app" in
    netbox) pw="$NB_DB";;
    gitea) pw="$GIT_DB";;
    netdisco) pw="$ND_DB";;
    keycloak) pw="$KC_DB_PASS";;
    tracker) pw="$TRACKER_DB";;
  esac
  psql -v ON_ERROR_STOP=1 --username postgres --dbname postgres --set=role="$app" --set=pw="$pw" <<'SQL'
CREATE ROLE :"role" LOGIN PASSWORD :'pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
SQL
  if [ "$app" != tracker ]; then
    createdb --username postgres --owner "$app" "$app"
    psql -v ON_ERROR_STOP=1 -U postgres -d "$app" -c "REVOKE CONNECT ON DATABASE $app FROM PUBLIC; GRANT CONNECT ON DATABASE $app TO $app;"
  fi
done
psql -v ON_ERROR_STOP=1 -U postgres -d netdisco <<'SQL'
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS hstore;
GRANT CONNECT ON DATABASE netdisco TO tracker;
ALTER ROLE tracker SET default_transaction_read_only = on;
SQL
