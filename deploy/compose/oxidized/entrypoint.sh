#!/bin/bash
# Runs as root only long enough to copy secrets from the Docker secret files into tmpfs owned by
# the oxidized user, then drops privileges. Nothing here is written to a persistent volume.
set -euo pipefail
umask 077
: "${BACKUP_REMOTE:?set BACKUP_REMOTE}" "${AGE_RECIPIENTS:?set AGE_RECIPIENTS}"
secrets=/run/secrets run=/run/oxidized home=/run/oxidized/home
# Oxidized writes one directory per group (site) next to `configs`, so it must own the whole tmpfs.
# archive-state: what each switch's last archive commit held (netops.oxidized.store), so an unchanged hourly fetch
# commits nothing. A volume: otherwise every restart would store every configuration once more.
install -d -o oxidized -g oxidized -m 0700 "$home" "$home/.ssh" "$home/crashes" /var/lib/oxidized /var/lib/oxidized/configs \
  /var/lib/oxidized/archive-state
for name in git_key known_hosts; do
  [ -s "$secrets/oxidized_$name" ] || { echo "missing secret oxidized_$name" >&2; exit 1; }
done
install -o oxidized -g oxidized -m 0400 "$secrets/oxidized_git_key" "$run/git_key"
# Optional observed-state repository (configs with secrets stripped): its own deploy key, empty file = off.
observed=()
if [ -n "${OBSERVED_REMOTE:-}" ]; then
  [ -s "$secrets/oxidized_observed_key" ] || { echo "OBSERVED_REMOTE is set but secret oxidized_observed_key is empty" >&2; exit 1; }
  install -o oxidized -g oxidized -m 0400 "$secrets/oxidized_observed_key" "$run/observed_key"
  observed=(OBSERVED_REMOTE "$OBSERVED_REMOTE" OBSERVED_KEY_FILE "$run/observed_key"
    NETOPS_STANDARDS_DIR /run/standards)
fi
install -o oxidized -g oxidized -m 0600 "$secrets/oxidized_known_hosts" "$home/.ssh/known_hosts"
touch /var/lib/oxidized-keys/known_hosts "$home/router.db"
cat /var/lib/oxidized-keys/known_hosts >> "$home/.ssh/known_hosts"
# Our inputs: ssh stops when switches refuse the login; cloudvision reads Arista switches there (connectors/cloudvision,
# empty file: no CloudVision).
cp -R /etc/oxidized/input /etc/oxidized/model "$home/"
install -o oxidized -g oxidized -m 0400 "$secrets/oxidized_cloudvision" "$run/cloudvision.env"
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
    NETOPS_ARCHIVE_STATE /var/lib/oxidized/archive-state \
    PATH /usr/local/bin:/usr/bin:/bin "${observed[@]}"
} > "$run/hook.env"
chown -R oxidized:oxidized "$home/config" "$home/router.db" "$run/hook.env" "$home/input" "$home/model"
# Oxidized does not start without a target, so wait here until NetBox lists one (healthcheck: `waiting`).
targets once || true
while [ ! -s "$home/router.db" ]; do
  [ -e "$home/waiting" ] || echo "NetBox lists no switch to back up yet (Operations > Jobs > Device list says why)" >&2
  touch "$home/waiting"
  sleep 60
  targets once || true
done
for name in device_user device_password; do
  [ -s "$secrets/oxidized_$name" ] || { echo "missing secret oxidized_$name" >&2; exit 1; }
done
rm -f "$home/waiting"
targets watch &
exec gosu oxidized env HOME="$home" OXIDIZED_HOME="$home" oxidized
