#!/bin/bash
# Runs as root only long enough to copy secrets from the Docker secret files into tmpfs owned by
# the oxidized user, then drops privileges. Nothing here is written to a persistent volume.
set -euo pipefail
umask 077
: "${BACKUP_REMOTE:?set BACKUP_REMOTE}" "${AGE_RECIPIENTS:?set AGE_RECIPIENTS}"
secrets=/run/secrets run=/run/oxidized home=/run/oxidized/home
# Oxidized writes one directory per group (site) next to `configs`, so it must own the whole tmpfs.
install -d -o oxidized -g oxidized -m 0700 "$home" "$home/.ssh" "$home/crashes" /var/lib/oxidized /var/lib/oxidized/configs
netops --inventory /run/inventory/devices.yml --library /run/catalog oxidized-targets > "$home/router.db"
# Device logins are needed only once the reviewed inventory has targets; an empty secret file means
# "not configured yet". The archive key and host keys are always required.
required="git_key known_hosts"
[ ! -s "$home/router.db" ] || required="device_user device_password $required"
for name in $required; do
  [ -s "$secrets/oxidized_$name" ] || { echo "missing secret oxidized_$name" >&2; exit 1; }
done
[ -s "$home/router.db" ] || echo "no reviewed targets in inventory/devices.yml; Oxidized idles" >&2
install -o oxidized -g oxidized -m 0400 "$secrets/oxidized_git_key" "$run/git_key"
install -o oxidized -g oxidized -m 0600 "$secrets/oxidized_known_hosts" "$home/.ssh/known_hosts"
# JSON strings are valid YAML scalars, so secrets need no manual quoting.
yaml() { jq -Rrs 'rtrimstr("\n") | tojson' "$secrets/$1"; }
{
  cat /etc/oxidized/config.yaml
  printf 'username: %s\npassword: %s\n' "$(yaml oxidized_device_user)" "$(yaml oxidized_device_password)"
} > "$home/config"
# The exec hook runs with an empty environment, so it sources this non-secret file instead.
{
  printf 'export %s=%q\n' BACKUP_REMOTE "$BACKUP_REMOTE" AGE_RECIPIENTS "$AGE_RECIPIENTS" \
    GIT_KEY_FILE "$run/git_key" GIT_KNOWN_HOSTS "$home/.ssh/known_hosts" HOME "$home" \
    PATH /usr/local/bin:/usr/bin:/bin
} > "$run/hook.env"
chown oxidized:oxidized "$home/config" "$home/router.db" "$run/hook.env"
exec gosu oxidized env HOME="$home" OXIDIZED_HOME="$home" oxidized
