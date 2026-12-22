#!/bin/sh
# Writes ./.env with fresh random secrets for every service (run once by automation/foundation.sh init).
# Escrow the resulting state/foundation/compose.env: it is the only copy of these passwords.
set -eu
umask 077
set -C
{
  for key in PG_ADMIN NB_DB GIT_DB ND_DB SEMAPHORE_DB TOFU_DB TRACKER_DB CACHE_PASS NB_SECRET NB_PEPPER \
    SEMAPHORE_ADMIN_PW SEMAPHORE_RUNNER_TOKEN; do
    printf '%s=%s\n' "$key" "$(openssl rand -hex 36)"
  done
  # Semaphore encrypts its key store with this (32 random bytes, base64).
  printf 'SEMAPHORE_ACCESS_KEY=%s\n' "$(openssl rand -base64 32)"
  # Gitea Actions instance runner token: Gitea reads it at start, the `ci` runner registers with it.
  printf 'CI_RUNNER_TOKEN=%s\n' "$(openssl rand -hex 24)"
} > .env
