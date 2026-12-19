#!/bin/sh
# Create or update every role and database in ./databases. Idempotent: runs on each `up` (service
# db-init), so a database added later also appears on an existing volume, and passwords follow
# compose.env. Never drops anything.
set -eu
list=/init/databases
psql() { command psql -v ON_ERROR_STOP=1 -X -q "$@"; }
grep -v '^[[:space:]]*\(#\|$\)' "$list" | while read -r kind name var extra; do
  password=$(printenv "$var") || { echo "missing $var for $name" >&2; exit 1; }
  psql -d postgres --set=role="$name" --set=pw="$password" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', :'role') WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'role') \gexec
ALTER ROLE :"role" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'pw';
SQL
  case $kind in
    database)
      psql -d postgres --set=db="$name" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'db') WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
REVOKE CONNECT ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO :"db";
SQL
      for ext in $(echo "${extra#extensions=}" | tr ',' ' '); do
        [ "$extra" != "${extra#extensions=}" ] || break
        psql -d "$name" -c "CREATE EXTENSION IF NOT EXISTS \"$ext\""
      done ;;
    reader)
      db=${extra#database=}
      psql -d postgres --set=role="$name" --set=db="$db" <<'SQL'
ALTER ROLE :"role" SET default_transaction_read_only = on;
GRANT CONNECT ON DATABASE :"db" TO :"role";
SQL
      ;;
    *) echo "unknown kind $kind" >&2; exit 1 ;;
  esac
done
echo "databases ready"
