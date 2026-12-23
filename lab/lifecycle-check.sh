#!/bin/sh
# Invoked only for a fresh lab created by lifecycle.sh. Never target a shared database.
set -eu
project=${1:?}
work=${2:?}
case "$project" in netops-lab-lifecycle-?*|netops-lab-cycle-?*) ;; *) exit 2 ;; esac
ND_DB=$(sed -n 's/^ND_DB=//p' "$work/.env")
TRACKER_DB=$(sed -n 's/^TRACKER_DB=//p' "$work/.env")
dc() { docker compose -p "$project" --env-file "$work/.env" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
root=/tmp/netops-acceptance
dc exec -T netbox mkdir -p "$root/lab"
for path in apps/automation/netops packages/inventory/netops_inventory connectors examples catalog tests/netbox_acceptance.py tests/lifecycle_acceptance.py; do
    dc cp "$path" "netbox:$root/"
done
dc cp lab/swis.py "netbox:$root/lab/"
for stage in initial updated; do
    site="$work/$stage/lab"
    mkdir -p "$site"
    cp examples/layout.yml "$site/"
    netops --inventory examples/inventory.yml neighbors --site lab --sample examples/observations.yml > "$site/observed.yml"
    if [ "$stage" = updated ]; then
        sed 's/West Leaf/New Wing/' examples/layout.yml > "$site/layout.yml"
    fi
    sh automation/render-site.sh examples/inventory.yml "$site"
    dc cp "$work/$stage" "netbox:$root/"
done
export LAB_ND_PASSWORD="$ND_DB" NETDISCO_DSN="postgresql://tracker:$TRACKER_DB@postgres/netdisco"
dc exec -T -e LAB_ND_PASSWORD -e NETDISCO_DSN -e PYTHONPATH="$root" -e DISPOSABLE_NETBOX=1 -e LIFECYCLE_LAB=1 netbox \
  /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py shell -c "exec(open('$root/netbox_acceptance.py').read())"
