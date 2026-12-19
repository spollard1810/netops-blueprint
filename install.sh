#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
[[ $EUID = 0 && $(pwd -P) = /srv/netops ]] || { echo 'Extract to /srv/netops on a dedicated Ubuntu VM. Run sudo bash install.sh'; exit 2; }
. /etc/os-release
[[ $ID = ubuntu && $VERSION_ID = 24.04 && $(uname -m) = x86_64 ]] || { echo 'Ubuntu 24.04 amd64 required'; exit 1; }
[[ -z ${DOCKER_HOST:-}${DOCKER_CONTEXT:-} && -z ${KUBECONFIG:-} ]] || { echo 'Do not use remote contexts'; exit 1; }
[[ $(stat -c %u .) = 0 && ! -L state ]] || exit 1
[[ -s manifests/compose.list && -s manifests/built.tar.zst ]] || { echo 'Use the built release, not a source checkout.'; exit 1; }
chmod 700 .
umask 077
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
if [[ ! -f state/installing ]]; then
  [[ ! -e state/foundation && ! -e /etc/netops && ! -e /usr/local/bin/netopsctl ]] || { echo 'Existing installation; refusing initial setup'; exit 1; }
  if ss -Hlnt | awk '{print $4}' | grep -E ':(2222|3000|3001|5000|8081|8083|8443)$'; then echo 'Reserved port is occupied'; exit 1; fi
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
  # Locally built images (runner, oxidized) ship in the release; never rebuilt on the host.
  zstdcat manifests/built.tar.zst | docker load >/dev/null
  touch state/packages
fi
install -m 755 netopsctl /usr/local/bin/netopsctl
install -d -m 0750 state/published
export PYTHONPATH=/srv/netops/apps/automation:/srv/netops/packages/inventory:/srv/netops
# Convert the single private YAML/JSON input after Ubuntu's YAML runtime is available.
python3 - <<'PY'
from tools.identity import save
from tools.synchronize import PLATFORM, configuration
cfg = configuration()
if any(source.get('enabled') for source in cfg['sources'].values()):
    raise SystemExit('Disable feed sources on first boot; enable with netopsctl configure after OpenBao setup.')
save(PLATFORM, cfg)
PY
# Service names resolve to this host's Caddy (127.0.0.1:8443) for operators and host-side commands.
grep -q 'netops.internal' /etc/hosts || echo '127.0.0.1 netbox.netops.internal gitea.netops.internal netdisco.netops.internal semaphore.netops.internal openbao.netops.internal health.netops.internal' >> /etc/hosts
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
if [[ ! -e state/foundation/compose.env ]]; then
  sh automation/foundation.sh init
  echo "NETBOX_EXTRA_CONFIG=/srv/netops/state/extra.py" >> state/foundation/compose.env
fi
sh automation/foundation.sh up
install -m644 deploy/appliance/boot.service /etc/systemd/system/netops-boot.service
systemctl daemon-reload
systemctl enable netops-boot.service
netopsctl initialize
touch state/installed
echo 'Services ready. Next (docs/appliance.md): sh automation/openbao.sh init, sudo netopsctl unseal,'
echo 'sudo netopsctl policies, store credentials, sudo netopsctl jobs plan, then sudo netopsctl verify.'
