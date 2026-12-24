#!/bin/bash
# Keeps Oxidized's targets current: whenever NetBox changes the device list, write router.db again, and tell a running
# Oxidized to reload it. Started by the entrypoint; `targets once` does one round.
#
# A switch is a target only once its SSH host key is known: from the known-hosts secret, or recorded here on first
# contact (inventory/onboarding.yml new_host_keys, default record). One read through CloudVision (read_from_cloudvision
# there) needs none. A recorded key is never replaced: if the switch answers with another one, Oxidized refuses it. After replacing a switch, forget its key:
#   sh automation/foundation.sh exec oxidized targets forget ADDRESS
set -uo pipefail
umask 077
list=/srv/inventory/devices.yml settings=/srv/settings/onboarding.yml
home=/run/oxidized/home learned=/var/lib/oxidized-keys/known_hosts
netops() { /usr/local/bin/netops --inventory "$list" --library /run/catalog "$@"; }

known_hosts() {
  cat /run/secrets/oxidized_known_hosts "$learned" > "$home/.ssh/known_hosts.new"
  chown oxidized:oxidized "$home/.ssh/known_hosts.new"
  chmod 600 "$home/.ssh/known_hosts.new"
  mv "$home/.ssh/known_hosts.new" "$home/.ssh/known_hosts"
}

round() {
  [ -s "$list" ] || return 1
  wanted=
  if grep -q '{' "$list"; then wanted=$(netops oxidized-targets --settings "$settings") || return 1; fi
  addresses=$(grep -v ,eoscloudvision, <<< "$wanted" | cut -d, -f2)
  record=true
  grep -Eq "^new_host_keys:[[:space:]]*[\"']?refuse" "$settings" 2>/dev/null && record=false
  for address in $addresses; do
    ssh-keygen -F "$address" -f "$home/.ssh/known_hosts" > /dev/null 2>&1 || echo "$address"
  done > "$home/unknown"
  if [ -s "$home/unknown" ] && $record; then
    ssh-keyscan -T 5 -t ed25519,ecdsa,rsa -f "$home/unknown" 2>/dev/null | grep -v '^#' > "$home/scanned"
    # ssh-keyscan cannot talk to older IOS (SHA-1 key exchange only). ssh can, and stops after it has the key.
    while IFS= read -r address; do
      ssh-keygen -F "$address" -f "$home/scanned" > /dev/null 2>&1 || echo "$address"
    done < "$home/unknown" | xargs -r -P 16 -I '{}' sh -c 'ssh -n -T -o BatchMode=yes -o PreferredAuthentications=none \
      -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$1/old.$2" -o HashKnownHosts=no -o ConnectTimeout=5 \
      -o HostKeyAlgorithms=+ssh-rsa -o KexAlgorithms=+diffie-hellman-group14-sha1,diffie-hellman-group-exchange-sha1 \
      -o Ciphers=+aes128-cbc,aes256-cbc -l netops "$2" exit > /dev/null 2>&1; :' sh "$home" '{}'
    cat "$home"/old.* >> "$home/scanned" 2>/dev/null
    rm -f "$home"/old.*
    if [ -s "$home/scanned" ]; then
      cat "$home/scanned" >> "$learned"
      echo "recorded the SSH host key of: $(cut -d' ' -f1 "$home/scanned" | sort -u | xargs)" >&2
      known_hosts
    fi
  fi
  ready=
  waiting=
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    address=$(cut -d, -f2 <<< "$line")
    if [[ $line == *,eoscloudvision,* ]] || ssh-keygen -F "$address" -f "$home/.ssh/known_hosts" > /dev/null 2>&1; then
      ready+="$line"$'\n'
    else
      waiting+=" $(cut -d, -f1 <<< "$line")"
    fi
  done <<< "$wanted"
  [ -z "$waiting" ] || echo "waiting for an SSH host key:$waiting" >&2
  if ! cmp -s <(printf '%s' "$ready") "$home/router.db"; then
    printf '%s' "$ready" > "$home/router.db.new"
    chown oxidized:oxidized "$home/router.db.new"
    mv "$home/router.db.new" "$home/router.db"
    echo "$(wc -l < "$home/router.db") switches to back up" >&2
    if [ -s "$home/pid" ]; then
      # Oxidized cannot run without a target: stop it, the container restarts and waits for one.
      if [ -n "$ready" ]; then curl --noproxy '*' -fsS -m 30 -o /dev/null http://127.0.0.1:8888/reload; else kill "$(cat "$home/pid")"; fi
    fi
  fi
  [ -z "$waiting" ]
}

case ${1:-} in
  once) round ;;
  forget)
    ssh-keygen -R "${2:?address}" -f "$learned" > /dev/null 2>&1
    rm -f "$learned.old"
    known_hosts
    echo "Forgot the recorded key of $2; its next key is recorded on the next round." ;;
  watch)
    # Every minute when the list changed; every ten minutes while a switch has no key yet.
    seen='' retry=0
    while sleep 60; do
      stamp=$(stat -c %Y-%s "$list" "$settings" 2>/dev/null)
      if [ "$stamp" != "$seen" ] || [ "$retry" -ge 10 ]; then
        if round; then retry=-1000000; else retry=0; fi
        seen=$stamp
      fi
      retry=$((retry + 1))
    done ;;
  *) echo 'targets once | watch | forget ADDRESS' >&2; exit 2 ;;
esac
