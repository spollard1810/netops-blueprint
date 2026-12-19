#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
[[ $EUID = 0 && $(pwd -P) = /srv/netops ]] || { echo 'Extract to /srv/netops on a dedicated Ubuntu VM. Run sudo bash install.sh'; exit 2; }
. /etc/os-release
[[ $ID = ubuntu && $VERSION_ID = 24.04 && $(uname -m) = x86_64 ]] || { echo 'Ubuntu 24.04 amd64 required'; exit 1; }
[[ -z ${DOCKER_HOST:-}${DOCKER_CONTEXT:-} && -z ${KUBECONFIG:-} ]] || { echo 'Do not use remote contexts'; exit 1; }
[[ $(stat -c %u .) = 0 && ! -L state ]] || exit 1
[[ -s manifests/compose.list && -s manifests/ee.tar.zst ]] || { echo 'Use the built release, not a source checkout.'; exit 1; }
chmod 700 .
umask 077
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
if [[ ! -f state/installing ]]; then
  [[ ! -e state/foundation && ! -e /etc/rancher/k3s && ! -e /etc/netops && ! -e /usr/local/bin/netopsctl ]] || { echo 'Existing installation; refusing initial setup'; exit 1; }
  if ss -Hlnt | awk '{print $4}' | grep -E ':(2222|3000|5000|6443|8081|8083|18200|18201|18443|18084|18444|18445|18446|18447)$'; then echo 'Reserved port is occupied'; exit 1; fi
  [[ $(df --output=avail -k . | tail -1) -gt 41943040 && $(nproc) -ge 4 && $(awk '/MemTotal/{print $2}' /proc/meminfo) -gt 15000000 ]] || { echo 'Need 40 GiB free, 4 CPUs, 16 GB RAM minimum'; exit 1; }
  mkdir -p state
  cp "${1:-deploy/appliance/platform.json}" state/platform.json
  touch state/installing
fi
[[ ! -e state/installed ]] || { echo 'Already installed. Use netopsctl status or upgrade.'; exit 1; }
if [[ ! -e state/packages ]]; then
  umask 022
  if [[ -d offline ]]; then
    mkdir -p state/apt-empty
    touch state/empty.list
    apt-get -y -o Dir::Etc::sourcelist=/srv/netops/state/empty.list -o Dir::Etc::sourceparts=/srv/netops/state/apt-empty --no-install-recommends install ./offline/debs/*.deb
  else
    apt-get update
    apt-get -y --no-install-recommends install docker.io docker-compose-v2 restic python3-requests python3-defusedxml python3-yaml python3-psycopg python3-jinja2 git jq zstd curl openssl rsync
  fi
  systemctl enable --now docker
  umask 077
  if [[ -d offline ]]; then
    docker load -i offline/compose.tar.zst >/dev/null
    while read -r image; do
      digest=${image##*@sha256:}
      tag=netops.local/locked:$digest
      [[ $(docker image inspect --format '{{.Id}}' "$tag") = "sha256:$digest" ]] || { echo "Digest mismatch: $image"; exit 1; }
      docker image tag "$tag" "${image%@*}"
    done < manifests/compose.list
  fi
  touch state/packages
fi
if [[ -d offline ]]; then
  # docker load preserves tags, not repository digests. Use verified local content IDs only.
  rm -rf deploy/compose/offline.d
  mkdir deploy/compose/offline.d
  for file in deploy/compose/services/*.yaml; do
    sed -E 's|image: [^ ]+@sha256:([0-9a-f]{64})|image: netops.local/locked:\1|g' "$file" > "deploy/compose/offline.d/${file##*/}"
  done
  sed 's|path: services/|path: offline.d/|' deploy/compose/compose.yaml > deploy/compose/offline.yaml
fi
install -m 755 netopsctl /usr/local/bin/netopsctl
install -d -m 0750 state/published
export PYTHONPATH=/srv/netops/apps/automation:/srv/netops/packages/inventory:/srv/netops
# Convert the single private YAML/JSON input after Ubuntu's YAML runtime is available.
python3 - <<'PY'
from tools.identity import save
from tools.synchronize import PLATFORM, configuration
cfg = configuration()
if any(source.get('enabled') for source in cfg['sources'].values()) or any(p['enabled'] for p in cfg.get('profiles',{}).values()):
    raise SystemExit('Disable integrations on first boot; enable with netopsctl configure after Vault setup.')
save(PLATFORM, cfg)
PY
APPLIANCE_HOST=$(jq -er .hostname state/platform.json)
export APPLIANCE_HOST
python3 - <<'PY'
from pathlib import Path
from netops import diagnostics
from netops_inventory.model import load
from tools.synchronize import configuration
configuration()
widgets=diagnostics.widgets(diagnostics.profile(load(Path('inventory/diagnostics.yml'))))
widgets[0]['config']['content']+=' · [Inventory feeds](/core/data-sources/) · [Compliance](/dcim/devices/?cf_ni_state__empty=false&include_columns=name,site,cf_ni_state,cf_ni_observed,cf_ni_valid_until,cf_ni_findings)'
file=Path('state/extra.py')
file.write_text('DEFAULT_DASHBOARD = '+repr(widgets)+'\n')
file.chmod(0o640)
PY
if [[ ! -e state/foundation/compose.env ]]; then sh automation/foundation.sh init; else sh automation/foundation.sh up; fi
if jq -e '.controllers == true' state/platform.json >/dev/null; then bash automation/controllers.sh install; fi
install -m644 deploy/appliance/boot.service /etc/systemd/system/netops-boot.service
systemctl daemon-reload
systemctl enable netops-boot.service
netopsctl initialize
netopsctl verify
touch state/installed
echo 'Ready. Read docs/appliance.md for operator access. Escrow credentials separately.'
