#!/bin/sh
# A fresh database, loopback-only simulated SWIS, no real inventory or network connections.
set -eu
cd "$(dirname "$0")/.."
mkdir -p lab/generated
work=$(mktemp -d lab/generated/lifecycle.XXXXXXXX)
project=netops-lab-lifecycle-$(openssl rand -hex 6)
(cd "$work" && sh ../../../deploy/compose/generate-env.sh)
dc() { docker compose -p "$project" --env-file "$work/.env" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
trap 'dc down --volumes; rm -rf "$work"' EXIT
dc up -d --wait --wait-timeout 480 postgres cache netbox
dc up -d nd-grants
dc wait nd-grants
sh lab/lifecycle-check.sh "$project" "$work"
