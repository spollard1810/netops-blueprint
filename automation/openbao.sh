#!/bin/sh
# OpenBao operations for the platform (service `openbao` in deploy/compose). Runs the `bao` CLI inside the
# container, so nothing is installed on the host.
#   init [SHARES THRESHOLD]   first start only: prints unseal key shares and the root token ONCE.
#                             Hand each share to a different person; nothing is written to disk.
#   unseal                    after every restart: asks for shares until unsealed (input hidden)
#   status                    seal state
#   admin                     make a new administrator token from 3 key shares (input hidden) and print it once. Needed to
#                             change logins or policies after setup deleted the first one. Revoke it afterwards.
#   revoke                    end the token you enter
#   policies                  (root or admin token) enable KV v2 + AppRole and (re)write the policies and roles
#                             generated from automation/secrets.yml: netops-read, netops-write, collector, editor
#   approle read|write        print the role_id and a NEW secret_id (paste into Semaphore's `openbao` variable
#                             group of project NetOps / NetOps write as BAO_ROLE_ID / BAO_SECRET_ID)
#   approle collector         save a NEW login for `netopsctl sync` to state/identity/sync/login.json
#   known-hosts FILE          replace known_hosts in devices/read and devices/write (after adding or rebuilding switches)
#   netdisco-queue            create the Netdisco account the `refresh` job logs in with, or give it a new password, and
#                             store it at netdisco/queue. Nothing is printed. Run again to rotate.
#   audit [LINES]             who used which secret, newest last (default 50 lines; no secret is in the log)
#   audit-rotate              start a new audit file; the old one stays in the volume under its date
#   okta                      enable Okta (OIDC) sign-in for people from OKTA_ISSUER, OPENBAO_OKTA_CLIENT_ID and
#                             OPENBAO_OKTA_CLIENT_SECRET in compose.env. Signed-in users get no policy until mapped:
#   okta-group GROUP POLICY   give members of one Okta group one human policy (netops-editor or an admin policy;
#                             never a job policy). docs/identity.md#okta
# Commands that change OpenBao ask for a token on stdin (hidden); it is never stored.
set -eu
cd "$(dirname "$0")/.."
env_file=state/foundation/compose.env
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$env_file")
bao() { dc exec -T openbao bao "$@" </dev/null; }
dc() { docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml "$@"; }
# tools/credentials.py runs in the runner image (it has the pinned Python libraries), not on the host.
py() { dc run --rm --no-deps -T -v "$PWD:/repo:ro" -w /repo -e PYTHONPATH=/repo --entrypoint python runner -m tools.credentials "$@"; }
ask_token() {
  printf 'OpenBao token: ' >&2
  stty -echo 2>/dev/null || true; read -r BAO_TOKEN; stty echo 2>/dev/null || true; echo >&2
  [ -n "$BAO_TOKEN" ] || { echo "empty token" >&2; exit 1; }
  export BAO_TOKEN
}
authed() { dc exec -T -e BAO_TOKEN openbao bao "$@"; }  # value passed from the environment, never argv
case ${1:-} in
  init)
    shares=${2:-5} threshold=${3:-3}
    [ "$threshold" -ge 2 ] && [ "$threshold" -lt "$shares" ] || { echo 'need 2 <= threshold < shares' >&2; exit 2; }
    bao operator init -key-shares="$shares" -key-threshold="$threshold"
    echo 'Distribute the shares now. Revoke the root token after setup: bao token revoke -self' >&2 ;;
  unseal)
    while bao status -format=json | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin)["sealed"] else 1)'; do
      printf 'Unseal key share: ' >&2
      stty -echo 2>/dev/null || true; read -r share; stty echo 2>/dev/null || true; echo >&2
      bao operator unseal "$share" >/dev/null
    done
    echo 'Unsealed.' ;;
  status) bao status || true ;;
  admin)
    bao operator generate-root -cancel >/dev/null 2>&1 || true
    started=$(bao operator generate-root -init -format=json)
    part() { python3 -c 'import json, sys; print(json.load(sys.stdin).get(sys.argv[1]) or "")' "$1"; }
    otp=$(echo "$started" | part otp) nonce=$(echo "$started" | part nonce) encoded=
    while [ -z "$encoded" ]; do
      printf 'Key share: ' >&2
      stty -echo 2>/dev/null || true; read -r share; stty echo 2>/dev/null || true; echo >&2
      encoded=$(printf '%s' "$share" | dc exec -T openbao bao operator generate-root -format=json -nonce="$nonce" - | part encoded_token)
    done
    bao operator generate-root -decode="$encoded" -otp="$otp"
    echo 'This token can do everything. When you are done with it: sh automation/openbao.sh revoke' >&2 ;;
  revoke)
    ask_token
    authed token revoke -self ;;
  policies)
    ask_token
    mount=$(py mount)
    authed secrets list -format=json | grep -q "\"$mount/\"" || authed secrets enable -path="$mount" kv-v2
    authed auth list -format=json | grep -q '"approle/"' || authed auth enable approle
    for role in read write collector editor; do
      py policy "$role" | authed policy write "netops-$role" -
    done
    # Short-lived job tokens; secret_ids expire after a year and are rotated with `approle`.
    for role in read write collector; do
      authed write "auth/approle/role/netops-$role" token_policies="netops-$role" \
        token_ttl=10m token_max_ttl=30m secret_id_ttl=8760h >/dev/null
    done
    echo "Policies and roles written from automation/secrets.yml (mount $mount)." ;;
  approle)
    case ${2:-} in read|write|collector) ;; *) echo 'approle read|write|collector' >&2; exit 2 ;; esac
    ask_token
    role_id=$(authed read -field=role_id "auth/approle/role/netops-$2/role-id")
    secret_id=$(authed write -f -field=secret_id "auth/approle/role/netops-$2/secret-id")
    if [ "$2" = collector ]; then
      # netopsctl sync reads feed credentials with this login (tools/identity.py COLLECTOR).
      umask 077; mkdir -p state/identity/sync
      printf '{"role_id": "%s", "secret_id": "%s"}\n' "$role_id" "$secret_id" > state/identity/sync/login.json
      echo 'Saved state/identity/sync/login.json'
    else
      echo "BAO_ROLE_ID=$role_id"
      echo "BAO_SECRET_ID=$secret_id"
    fi ;;
  okta)
    setting() { sed -n "s/^$1=//p" "$env_file"; }
    issuer=$(setting OKTA_ISSUER) id=$(setting OPENBAO_OKTA_CLIENT_ID) secret=$(setting OPENBAO_OKTA_CLIENT_SECRET)
    [ -n "$issuer" ] && [ -n "$id" ] && [ -n "$secret" ] ||
      { echo 'Set OKTA_ISSUER, OPENBAO_OKTA_CLIENT_ID and OPENBAO_OKTA_CLIENT_SECRET in compose.env first.' >&2; exit 1; }
    ask_token
    authed auth list -format=json | grep -q '"oidc/"' || authed auth enable oidc
    # The client secret goes in on stdin, never on a command line.
    printf '{"oidc_discovery_url": "%s", "oidc_client_id": "%s", "oidc_client_secret": "%s", "default_role": "okta"}' \
      "${issuer%/}" "$id" "$secret" | dc exec -T -e BAO_TOKEN openbao bao write auth/oidc/config - >/dev/null
    authed write auth/oidc/role/okta - >/dev/null <<'JSON'
{"user_claim": "sub", "groups_claim": "groups", "oidc_scopes": ["openid", "profile", "email", "groups"],
 "allowed_redirect_uris": ["https://openbao.netops.internal:8443/ui/vault/auth/oidc/oidc/callback",
                           "http://localhost:8250/oidc/callback"],
 "token_policies": ["default"], "token_ttl": "1h", "token_max_ttl": "8h"}
JSON
    echo 'Okta sign-in enabled (role okta, no policy yet). Map a group: sh automation/openbao.sh okta-group GROUP POLICY' ;;
  okta-group)
    [ "$#" = 3 ] || { echo 'okta-group GROUP POLICY' >&2; exit 2; }
    case $3 in netops-read|netops-write|netops-collector) echo 'Job policies belong to AppRoles, not people.' >&2; exit 2 ;; esac
    ask_token
    accessor=$(authed auth list -format=json | python3 -c 'import json, sys; print(json.load(sys.stdin)["oidc/"]["accessor"])')
    group=$(authed write -field=id "identity/group/name/okta-$2" type=external policies="$3")
    authed write identity/group-alias name="$2" mount_accessor="$accessor" canonical_id="$group" >/dev/null
    echo "Okta group $2 -> OpenBao policy $3" ;;
  known-hosts)
    [ "$#" = 2 ] && [ -s "$2" ] || { echo 'known-hosts FILE' >&2; exit 2; }
    ask_token
    mount=$(py mount)
    for path in devices/read devices/write; do
      dc exec -T -e BAO_TOKEN openbao bao kv patch -mount="$mount" "$path" known_hosts=- < "$2" >/dev/null
    done
    echo "known_hosts in $mount/devices/read and $mount/devices/write replaced from $2" ;;
  netdisco-queue)
    ask_token
    mount=$(py mount)
    ND_PASS=$(openssl rand -hex 24); export ND_PASS
    # OpenBao first: if it refuses, the account keeps the password it has. Hashed by Netdisco's own code.
    printf '{"url": "%s", "username": "netops-queue", "password": "%s"}' \
      "${NETDISCO_URL:-https://netdisco.netops.internal:8443}" "$ND_PASS" |
      authed kv put -mount="$mount" netdisco/queue - >/dev/null
    dc exec -T -e ND_PASS nd-backend /home/netdisco/bin/netdisco-env perl -e '
      use App::Netdisco; use Dancer qw/:script/; use Dancer::Plugin::DBIC qw/schema/; use Dancer::Plugin::Passphrase;
      schema("netdisco")->resultset("User")->update_or_create({username => "netops-queue",
        fullname => "Refresh endpoints button (automation/openbao.sh)", token => undef, token_from => undef,
        password => passphrase($ENV{ND_PASS})->generate, admin => "true", port_control => "false"});'
    echo "Netdisco account netops-queue has a new password, stored at $mount/netdisco/queue" ;;
  audit)
    lines=${2:-50}
    echo "$lines" | grep -Eqx '[0-9]{1,6}' || { echo 'audit [LINES]' >&2; exit 2; }
    # Two entries per request; the response entry also says whether it was allowed.
    dc exec -T openbao cat /openbao/logs/audit.log | python3 -c '
import collections, json, sys
rows = collections.deque(maxlen=int(sys.argv[1]))
for line in sys.stdin:
    entry = json.loads(line)
    if entry["type"] == "response":
        request, auth = entry["request"], entry.get("auth") or {}
        who = (auth.get("metadata") or {}).get("role_name") or auth.get("display_name") or "-"
        rows.append((entry["time"][:19], who, request["operation"], request["path"], entry.get("error", "").split("\n")[0]))
for row in rows:
    print("%-19s  %-16s  %-7s  %s  %s" % row)' "$lines" ;;
  audit-rotate)
    # shellcheck disable=SC2016 # expanded inside the container
    dc exec -T openbao sh -c 'mv /openbao/logs/audit.log "/openbao/logs/audit-$(date -u +%Y%m%dT%H%M%SZ).log" && kill -HUP 1'
    echo 'New audit file started.' ;;
  *) sed -n '2,25p' "$0" >&2; exit 2 ;;
esac
