#!/bin/sh
# Lab only: record the SSH host keys of the switches in lab/devices/inventory.yml right after they first booted
# (trust on first use is acceptable only here: we just created these switches on a closed network).
# Run on the platform host from the repository root after `docker compose -f lab/devices/compose.yaml up`:
#   sh lab/devices/trust.sh        # asks for an OpenBao token (hidden) to update the job logins' known_hosts
# Writes state/lab/switch_known_hosts and state/oxidized/secrets/known-hosts (keeps its Git server lines),
# replaces known_hosts in OpenBao devices/read + devices/write, and restarts Oxidized so it reads the new file.
set -eu
cd "$(dirname "$0")/../.."
addresses=$(sed -n 's/^ *address: *"\{0,1\}\([0-9.]*\)"\{0,1\} *$/\1/p' lab/devices/inventory.yml)
[ -n "$addresses" ] || { echo 'no addresses in lab/devices/inventory.yml' >&2; exit 1; }
umask 077
mkdir -p state/lab state/oxidized/secrets
scan=$(mktemp)
trap 'rm -f "$scan"' EXIT
for address in $addresses; do
  ssh-keyscan -T 10 -t rsa,ed25519 "$address" 2>/dev/null > "$scan.one" || true
  [ -s "$scan.one" ] || { rm -f "$scan.one"; echo "no SSH answer from $address (still booting?)" >&2; exit 1; }
  cat "$scan.one" >> "$scan"; rm -f "$scan.one"
done
cp "$scan" state/lab/switch_known_hosts
oxidized=state/oxidized/secrets/known-hosts
# Keep every other line (the Git server's key); replace the lines of the inventory's switches.
others=$(mktemp)
# shellcheck disable=SC2086 # join the addresses with spaces
[ ! -f "$oxidized" ] || awk -v list="$(echo $addresses)" 'BEGIN { n = split(list, a, " "); for (i = 1; i <= n; i++) skip[a[i]] = 1 }
  !/^#/ && !($1 in skip)' "$oxidized" > "$others"
cat "$others" "$scan" > "$oxidized"
rm -f "$others"
echo "Host keys of $(echo "$addresses" | wc -l) switches written to state/lab/switch_known_hosts and $oxidized"
sh automation/openbao.sh known-hosts state/lab/switch_known_hosts
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' state/foundation/compose.env)
# oxidized-trigger shares Oxidized's network, which a restart replaces: restart it after Oxidized, or a push can no
# longer ask for an immediate fetch.
docker restart "$project-oxidized-1" >/dev/null
docker restart "$project-oxidized-trigger-1" >/dev/null
echo 'Oxidized restarted with the new known hosts.'
