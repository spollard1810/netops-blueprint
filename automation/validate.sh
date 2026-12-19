#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
uv sync --locked --all-packages --all-extras
. .venv/bin/activate
ruff check apps packages tools tests lab automation
ruff format --check apps packages tools tests lab automation
python -m unittest discover -s tests
netops --inventory examples/inventory.yml intent-preview access-01 examples/intent/policy.yml > /dev/null
python -m tools.environment examples/appliance/environment.yml > /dev/null
python -m netops.provision examples/CHG-4100.yml --inventory examples/inventory.yml
for file in changes/CHG-*.yml; do
    [ -f "$file" ] || continue
    python -m netops.provision "$file" --inventory inventory/devices.yml
done
python tools/migration/plan.py examples/job-templates.json examples/job-map.yml
python -m tools.migration.ownership examples/awx/templates.json examples/awx/operations.yml examples/awx/routes.yml
netops --inventory examples/inventory.yml validate examples/facts.json
netops --inventory examples/inventory.yml oxidized-targets > /dev/null
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
python -m netops_inventory.intake examples/swis.json --approved examples/inventory.yml > "$work/candidates.json"
ansible-playbook -i localhost, automation/bootstrap.yml -e operation=rehearse
for policy in inventory/sites/*.yml; do
    [ -f "$policy" ] || continue
    netops --inventory inventory/devices.yml site-check "$policy"
done
netops --inventory examples/inventory.yml neighbors --sample examples/observations.yml > "$work/links.yml"
netops --inventory examples/inventory.yml diagram "$work/links.yml" examples/layout.yml > "$work/topology.mmd"
diff -u examples/topology.mmd "$work/topology.mmd"
ansible-playbook -i localhost, --syntax-check automation/run.yml
ansible-galaxy collection install -r automation/collections.yml -p "$work/collections"
ansible-playbook -i localhost, --syntax-check automation/reconcile.yml
for playbook in netbox-objects awx-objects write/interface-description write/hostname write/mac-notification; do
    ANSIBLE_COLLECTIONS_PATH="$work/collections" ansible-playbook -i localhost, --syntax-check "automation/$playbook.yml"
done
for file in install.sh netopsctl automation/controllers.sh automation/enable-sync.sh automation/package.sh automation/release-ops.sh; do bash -n "$file"; done
sh -n automation/foundation.sh
python -m netops_inventory.setup check-nvrs examples/cameras.yml --devices examples/inventory.yml
if [ -f inventory/devices.yml ]; then
    python -m netops_inventory.setup check-nvrs --devices inventory/devices.yml
else
    python -m netops_inventory.setup check-nvrs
fi
python -m netops_inventory.setup awx --registry examples/cameras.yml > "$work/credential-types.json"
python lab/routers.py generate
docker compose -f lab/generated/compose.json config -q
cd deploy/compose
sh generate-env.sh
docker compose --profile '*' config -q
