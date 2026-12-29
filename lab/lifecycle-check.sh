#!/bin/sh
# Invoked only for a fresh lab created by lifecycle.sh. Never target a shared database.
set -eu
project=${1:?}
work=${2:?}
case "$project" in netops-lab-lifecycle-?*|netops-lab-cycle-?*) ;; *) exit 2 ;; esac
TRACKER_DB=$(sed -n 's/^TRACKER_DB=//p' "$work/.env")
dc() { docker compose -p "$project" --env-file "$work/.env" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
root=/tmp/netops-acceptance
dc exec -T netbox mkdir -p "$root/lab" "$root/gitops/netbox"
for path in apps/automation/netops packages/inventory/netops_inventory connectors examples catalog tests/netbox_acceptance.py tests/lifecycle_acceptance.py; do
    dc cp "$path" "netbox:$root/"
done
dc cp gitops/netbox/custom-fields.yml "netbox:$root/gitops/netbox/"
dc cp lab/https.py "netbox:$root/lab/"
dc cp lab/swis.py "netbox:$root/lab/"
export NETDISCO_DSN="postgresql://tracker:$TRACKER_DB@postgres/netdisco"
dc exec -T -e NETDISCO_DSN -e PYTHONPATH="$root" -e DISPOSABLE_NETBOX=1 -e LIFECYCLE_LAB=1 netbox \
  /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py shell -c "exec(open('$root/netbox_acceptance.py').read())"
