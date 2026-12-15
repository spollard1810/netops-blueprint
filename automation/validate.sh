#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
uv sync --locked --all-packages --all-extras
. .venv/bin/activate
ruff check apps packages tools tests lab automation
ruff format --check apps packages tools tests lab automation
python -m unittest discover -s tests
python tools/migration/plan.py examples/job-templates.json examples/job-map.yml
python lab/fleet.py
netops --inventory examples/inventory.yml validate examples/facts.json
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
netops --inventory examples/inventory.yml neighbors --sample examples/observations.yml > "$work/links.yml"
netops --inventory examples/inventory.yml diagram "$work/links.yml" examples/layout.yml > "$work/topology.mmd"
diff -u examples/topology.mmd "$work/topology.mmd"
ansible-playbook -i localhost, --syntax-check automation/run.yml
python -m netops_inventory.setup awx --registry examples/cameras.yml > "$work/credential-types.json"
python lab/routers.py generate
docker compose -f lab/generated/compose.json config -q
DATA_DIR="$PWD/examples" LOCATOR_ENV="$work/empty.env"; export DATA_DIR LOCATOR_ENV
touch "$LOCATOR_ENV"
docker compose -f deploy/existing/compose.yaml config -q
cd deploy/compose
sh generate-env.sh
docker compose --profile '*' config -q
