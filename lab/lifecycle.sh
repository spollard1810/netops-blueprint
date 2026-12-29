#!/bin/sh
# A fresh database, loopback-only simulated SWIS, no real inventory or network connections.
set -eu
cd "$(dirname "$0")/.."
mkdir -p lab/generated
work=$(mktemp -d lab/generated/lifecycle.XXXXXXXX)
project=netops-lab-lifecycle-$(openssl rand -hex 6)
(cd "$work" && sh ../../../deploy/compose/generate-env.sh)
# Fresh clones have neither an installed platform CA bundle nor a controller token. Never borrow either.
export CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt NETBOX_SECRETS_DIR="$PWD/$work" NETOPS_VERSION="$project"
install -m 644 /dev/null "$work/semaphore-token"
mkdir -p "$work/inventory"
export LAB_SETTINGS="$PWD/$work/inventory"
dc() { docker compose -p "$project" --env-file "$work/.env" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
trap 'dc down --volumes; docker image rm "netops/netbox:$project" >/dev/null 2>&1 || true; rm -rf "$work"' EXIT
dc build netbox
dc up -d --wait --wait-timeout 480 postgres cache netbox
# NetBox already waited for db-init. A short job may exit before `compose wait` can find it.
dc run --rm --no-deps -T nd-init
dc run --rm --no-deps -T nd-grants
sh lab/lifecycle-check.sh "$project" "$work"
