#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
: "${LAB_PROJECT:?set a disposable Compose project prefixed netops-lab-}"
case "$LAB_PROJECT" in netops-lab-?*) ;; *) exit 1 ;; esac
dc() { docker compose -p "$LAB_PROJECT" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
python3 lab/routers.py collect
root=/tmp/netops-acceptance
dc exec -T netbox mkdir -p "$root/gitops/netbox"
dc cp gitops/netbox/custom-fields.yml "netbox:$root/gitops/netbox/"
for path in apps/automation/netops packages/inventory/netops_inventory connectors catalog examples tests/netbox_acceptance.py lab/generated/observed.json; do
    dc cp "$path" "netbox:$root/"
done
dc exec -T -e PYTHONPATH="$root" -e DISPOSABLE_NETBOX=1 -e LIVE_FRR=1 netbox \
    /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py shell -c "exec(open('$root/netbox_acceptance.py').read())"
