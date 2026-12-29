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
  # Opens OpenBao at every start (openbao/config.hcl). Without it the stored logins are lost, backups included.
  printf 'OPENBAO_SEAL_KEY=%s\n' "$(openssl rand -base64 32)"
  # Encrypts the backups (tools/setup/upkeep.py): the one thing to keep outside this server.
  printf 'BACKUP_PASSWORD=%s\n' "$(openssl rand -hex 16)"
  # The upkeep job reports to the health page with it (gatus.yaml).
  printf 'HEALTH_TOKEN=%s\n' "$(openssl rand -hex 24)"
  # Node-RED (services/nodered.yaml): the token on its webhooks, the key for logins typed into nodes, and its first login.
  for key in FLOWS_TOKEN FLOWS_SECRET FLOWS_ADMIN_PW; do
    printf '%s=%s\n' "$key" "$(openssl rand -hex 24)"
  done
  # Gitea encrypts what it stores of logins with it (services/gitea.yaml).
  printf 'GITEA_SECRET_KEY=%s\n' "$(openssl rand -hex 32)"
  # Gitea Actions instance runner token: Gitea reads it at start, the `ci` runner registers with it.
  printf 'CI_REGISTRATION_TOKEN=%s\n' "$(openssl rand -hex 24)"
} > .env
