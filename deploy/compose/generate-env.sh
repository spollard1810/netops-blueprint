#!/bin/sh
set -eu
umask 077
set -C
{
  for key in PG_ADMIN NB_DB GIT_DB ND_DB TRACKER_DB KC_DB_PASS CACHE_PASS NB_SECRET NB_PEPPER KC_ADMIN; do
    printf '%s=%s\n' "$key" "$(openssl rand -hex 36)"
  done
} > .env
