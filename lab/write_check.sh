#!/bin/sh
# Lab only: what the playbooks in automation/write/ really do to a switch, also while somebody else works on it. Every job runs in a
# container of the runner image, as in operation. The switches are three emulated Catalysts (lab/devices/ios), on a network of their
# own. lab/write_check.py has the cases and stands in for OpenBao, NetBox and Oxidized.
#   sh lab/write_check.sh                                             about 30 minutes
#   VEOS_IMAGE_DIR=/path/to/veos-4.23.2.1 sh lab/write_check.sh       about 50, also on an Arista (docs/lab.md); needs /dev/kvm
# Needs Docker, openssl and python3; touches no installation on this host. RUNNER=IMAGE takes a runner image that is there already.
# It must have exactly this code, or the jobs refuse to change anything.
set -eu
cd "$(dirname "$0")/.."
[ -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}" ] || { echo 'Unset DOCKER_HOST and DOCKER_CONTEXT: lab engine only' >&2; exit 1; }
name=${NAME:-netops-lab-write-$$} runner=${RUNNER:-}
work=$(mktemp -d)
clean() {
  set +e
  docker rm -f "$name-job" "$name-world" "$name-db" "$name-lab-ios1" "$name-lab-ios2" "$name-lab-ios3" "$name-lab-eos1"
  docker network rm "$name"
  docker volume rm "$name" "$name-lab-eos1"
  docker rmi "$name-runner" "$name-ios" "$name-eos"
  rm -rf "$work"
} > /dev/null 2>&1
trap clean EXIT
trap 'exit 1' INT TERM
if [ -z "$runner" ]; then
  runner=$name-runner
  docker build -q -t "$runner" --secret "id=company-ca,src=${SSL_CERT_FILE:-/etc/ssl/certs/ca-certificates.crt}" -f deploy/runner/Dockerfile . > /dev/null
fi
docker build -q -t "$name-ios" lab/devices/ios > /dev/null
[ -z "${VEOS_IMAGE_DIR:-}" ] || docker build -q -t "$name-eos" lab/devices/veos > /dev/null
mkdir "$work/secrets" "$work/world" "$work/firmware"
mkdir -m 777 "$work/gate"
for secret in lab_admin_password lab_rw_password lab_ro_password lab_snmp_community; do
  openssl rand -hex 12 > "$work/secrets/$secret"
done
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=lab -addext 'subjectAltName=DNS:openbao,DNS:netbox' \
  -keyout "$work/world/key.pem" -out "$work/world/ca.pem" 2> /dev/null
chmod 644 "$work/world/ca.pem"
# The first of these test networks (RFC 2544) that nothing here uses.
for n in $(seq 64 127); do
  export NET="198.18.$n"
  docker network create --internal --subnet "$NET.0/24" "$name" > /dev/null 2>&1 && break
done
python3 -I lab/write_check.py "$name" "$work" "$runner" ${VEOS_IMAGE_DIR:+"$VEOS_IMAGE_DIR"}
echo 'WRITES PASSED'
