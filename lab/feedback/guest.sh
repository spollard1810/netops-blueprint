#!/bin/sh
# Inside a fresh lab/vm.sh guest only. No ports published and no route from job containers to the LAN.
set -eu
cd "$(dirname "$0")/../.."
[ "$(cat /var/lib/cloud/data/instance-id)" = netops-24.04 ] && [ "$(systemd-detect-virt)" = kvm ] || exit 1
[ -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}" ] || exit 1
if ! command -v docker >/dev/null; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io docker-compose-v2 docker-buildx python3-venv >/dev/null
fi
[ "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" = unix:///var/run/docker.sock ] || exit 1
[ -z "$(docker ps -aq)" ] || { echo 'Need an empty guest' >&2; exit 1; }
python3 -m venv /opt/checks
/opt/checks/bin/pip install -q --require-hashes --no-deps -r lab/feedback/requirements.txt
docker version --format 'Docker {{.Server.Version}}, API {{.Server.MinAPIVersion}} to {{.Server.APIVersion}}'
/opt/checks/bin/python - <<'PY'
from pathlib import Path
import subprocess
import yaml
services = yaml.safe_load(Path('lab/feedback/controller.yaml').read_text())['services']
images = [services[s]['image'] for s in ('controller', 'rte', 'mysql')]
images.append(services['rte']['environment']['RTE_IMAGE'])
images.append(yaml.safe_load(Path('deploy/compose/services/postgres.yaml').read_text())['x-pg-image'])
images.append(yaml.safe_load(Path('deploy/compose/services/netdisco.yaml').read_text())['x-nd-backend-image'])
images.append(yaml.safe_load(Path('deploy/compose/services/cache.yaml').read_text())['services']['cache']['image'])
images.append(Path('deploy/compose/nodered/Dockerfile').read_text().split('FROM ', 1)[1].split()[0])
for image in images:
    if '@sha256:' not in image:
        raise SystemExit('Unpinned lab image')
    present = subprocess.run(['docker', 'image', 'inspect', image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if present.returncode:
        subprocess.run(['docker', 'pull', '-q', image], check=True)
PY
docker build -q -t feedback/netbox:lab -f deploy/compose/netbox/Dockerfile \
    --secret id=company-ca,src=/etc/ssl/certs/ca-certificates.crt .
# RTE 7.13.0 uses API 1.41. Docker 29.1 in the Ubuntu guest requires 1.44 by default.
# Runtime drop-in only; never modify the outer host's Docker service.
if [ "$(docker version --format '{{.Server.MinAPIVersion}}')" = 1.44 ]; then
    dropin=/run/systemd/system/docker.service.d
    mkdir -p "$dropin"
    printf '%s\n' '[Service]' 'Environment=DOCKER_MIN_API_VERSION=1.41' > "$dropin/feedback.conf"
    systemctl daemon-reload
    systemctl restart docker
    [ "$(docker version --format '{{.Server.MinAPIVersion}}')" = 1.41 ] || exit 1
fi
# Only the guest daemon is available to RTE. Its job containers use docker0, not the Compose networks.
iptables -I DOCKER-USER -i docker0 -j DROP
iptables -I INPUT -i docker0 -j DROP
trap 'iptables -D INPUT -i docker0 -j DROP; iptables -D DOCKER-USER -i docker0 -j DROP' EXIT
umask 077
/opt/checks/bin/python lab/feedback/controller.py
