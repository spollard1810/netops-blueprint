#!/bin/sh
# Lab only: record the SSH host keys of the switches in lab/devices/inventory.yml right after they first booted. Trust on first use
# is acceptable only here: these switches were just made, on a closed network. So it stops unless each address is that of a running
# container of this host's own lab (lab/devices/compose.yaml).
# Run on the platform host from the repository root after `docker compose -f lab/devices/compose.yaml up`:
#   sh lab/devices/trust.sh
# Writes state/lab/switch_known_hosts and state/oxidized/secrets/known-hosts (keeps its other lines), puts the keys into known_hosts of
# devices/read and devices/write in OpenBao, where those of other switches stay, and restarts Oxidized so it reads the new file.
# It asks nothing: with the recovery key in state/foundation/admin it makes an administrator token for OpenBao that ends after this.
# OpenBao's audit log has each use.
set -eu
cd "$(dirname "$0")/../.."
addresses=$(sed -n 's/^ *address: *"\{0,1\}\([0-9.]*\)"\{0,1\} *$/\1/p' lab/devices/inventory.yml)
[ -n "$addresses" ] || { echo 'no addresses in lab/devices/inventory.yml' >&2; exit 1; }
running=$(docker ps -q --filter label=com.docker.compose.project=netops-lab)
# shellcheck disable=SC2086 # one word per container
[ -z "$running" ] || running=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' $running)
for address in $addresses; do
  case " $(echo "$running" | tr '\n' ' ') " in
    *" $address "*) ;;
    *) echo "$address is no switch of the lab on this host: nothing was read or stored" >&2; exit 1 ;;
  esac
done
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
# shellcheck disable=SC2086,SC2116 # join the addresses with spaces
[ ! -f "$oxidized" ] || awk -v list="$(echo $addresses)" 'BEGIN { n = split(list, a, " "); for (i = 1; i <= n; i++) skip[a[i]] = 1 }
  !/^#/ && !($1 in skip)' "$oxidized" > "$others"
cat "$others" "$scan" > "$oxidized"
rm -f "$others"
echo "Host keys of $(echo "$addresses" | wc -l) switches written to state/lab/switch_known_hosts and $oxidized"
PYTHONPATH=$PWD state/venv/bin/python - state/lab/switch_known_hosts << 'EOF'
import sys
from pathlib import Path

from tools.setup.push_login import by_address, merged
from tools.setup.services import Vault

new, store = Path(sys.argv[1]).read_text(encoding="utf-8"), Vault()
lines = [line for line in new.splitlines() if line and not line.startswith("#")]
try:
    for path in ("devices/read", "devices/write"):
        if login := store.get(path):
            known = merged(login.get("known_hosts", ""), lines, set(by_address(new)))
            store.put(path, **login | {"known_hosts": known})
finally:
    Vault.end()
EOF
echo 'and to devices/read and devices/write in OpenBao'
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' state/foundation/compose.env)
# oxidized-trigger shares Oxidized's network, which a restart replaces: restart it after Oxidized, or a push can no
# longer ask for an immediate fetch.
docker restart "$project-oxidized-1" >/dev/null
docker restart "$project-oxidized-trigger-1" >/dev/null
echo 'Oxidized restarted with the new known hosts.'
