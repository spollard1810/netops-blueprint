#!/bin/bash
# Dedicated single-node Ubuntu appliance. Cold snapshots only. Never restore across hosts or projects.
set -euo pipefail
cd /srv/netops
umask 077
exec 9>/run/lock/netops-release
flock -n 9 || { echo 'Maintenance already running'; exit 1; }
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' state/foundation/compose.env)
[[ $project =~ ^netops-poc-[a-f0-9]{16}$ ]] || exit 1
runtime=(/srv/netops/state)
for name in git media pg valkey; do
  volume=$(docker volume inspect --format '{{.Mountpoint}}' "${project}_$name")
  [[ $volume == /var/lib/docker/volumes/${project}_"$name"/_data ]] || exit 1
  runtime+=("$volume")
done
if jq -e .controllers state/platform.json >/dev/null; then
  runtime+=(/var/lib/rancher/k3s/server /var/lib/rancher/k3s/storage /etc/rancher)
fi
for dir in "${runtime[@]}"; do [[ -d $dir && ! -L $dir ]] || exit 1; done
cold() {
  if [[ -n $(docker ps -q --filter "name=^/${project}-") ]] || systemctl is-active --quiet k3s || systemctl is-active --quiet netops-sync.timer; then
    echo 'Run netopsctl stop after draining work; maintenance requires a stopped installation.' >&2; exit 1
  fi
  if [[ -d /var/lib/rancher/k3s/storage ]] && [[ -n $(find /var/lib/rancher/k3s/storage -name postmaster.pid -print -quit) ]]; then echo 'AWX database is not quiesced'; exit 1; fi
}
repo() {
  : "${RESTIC_REPOSITORY:?set an initialized repository outside the installation}"
  : "${RESTIC_PASSWORD_FILE:?set protected password file outside the installation}"
  [[ $RESTIC_REPOSITORY != /srv/netops* && $RESTIC_PASSWORD_FILE != /srv/netops* ]] || exit 1
  restic cat config >/dev/null
}
case $1 in
  backup)
    repo; cold
    restic backup --tag "$project" --tag "$(cat VERSION)" "${runtime[@]}"
    restic check ;;
  restore)
    repo; cold
    [[ ${2:-} =~ ^[0-9a-f]{64}$ && ${3:-} == --replace-stopped ]] || { echo 'Specify the full snapshot ID and --replace-stopped'; exit 1; }
    restic snapshots --json "$2" | jq -e --arg p "$project" --arg v "$(cat VERSION)" --arg h "$(hostname)" 'length==1 and .[0].hostname==$h and (.[0].tags|index($p)!=null and index($v)!=null)' >/dev/null
    staged=$(mktemp -d /srv/restore.XXXXXXXX)
    echo "Validating into $staged before replacement"
    restic restore --verify --target "$staged" "$2"
    for dir in "${runtime[@]}"; do [[ -d $staged$dir && ! -L $staged$dir ]] || exit 1; done
    grep -Fxq "COMPOSE_PROJECT_NAME=$project" "$staged/srv/netops/state/foundation/compose.env"
    for dir in "${runtime[@]}"; do rsync -aHAX --numeric-ids --delete "$staged$dir/" "$dir/"; done
    rm -rf -- "$staged"
    echo 'Snapshot restored. Inspect state, then start and verify.' ;;
  upgrade|rollback)
    cold
    # Only application/automation updates with identical platform contracts. No DB down-migrations.
    base=/srv/netops-releases
    mkdir -p "$base"
    if [[ $1 == upgrade ]]; then
      [[ ${2:-} = /* && -f $2 && -s /etc/netops/release.pub ]] || { echo 'Supply an absolute signed online release path and configure /etc/netops/release.pub'; exit 1; }
      openssl pkeyutl -verify -pubin -inkey /etc/netops/release.pub -rawin -in "$2.sha256" -sigfile "$2.sig"
      [[ $(sha256sum "$2" | cut -d' ' -f1) == $(cut -d' ' -f1 "$2.sha256") ]] || exit 1
      source=$(mktemp -d "$base/stage.XXXXXX")
      tar --extract --gzip --no-same-owner --file "$2" --directory "$source" --strip-components=1
      [[ ! -d $source/offline && $(cat "$source/VERSION") != "$(cat VERSION)" ]] || exit 1
    else
      source=$base/previous
      [[ -f $source/VERSION ]] || { echo 'No previous release'; exit 1; }
    fi
    for path in deploy/compose/compose.yaml deploy/compose/services deploy/appliance deploy/k8s manifests automation/controllers.sh automation/reconcile.py automation/reconcile.yml; do
      diff -qr -x identity-offline.yaml "$path" "$source/$path" >/dev/null || { echo "Incompatible platform files: $path. Rehearse on a fresh VM."; exit 1; }
    done
    sync_release() {
      rsync -a --delete --exclude=/offline --exclude=/state --exclude=offline.yaml --exclude=offline.d --exclude=identity-offline.yaml --exclude=__pycache__ --exclude=/.git "$1/" "$2/"
      chmod 700 "$2"
    }
    if [[ $1 == upgrade ]]; then sync_release /srv/netops "$base/previous"; fi
    sync_release "$source" /srv/netops
    install -m755 netopsctl /usr/local/bin/netopsctl
    echo "Installed $(cat VERSION); start and verify before admitting work." ;;
  *) exit 2 ;;
esac
