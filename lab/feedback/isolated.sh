#!/bin/sh
# Run via SSH on a dedicated KVM lab host. Use a fresh disk, key and cloud-init directory.
set -eu
cd "$(dirname "$0")/../.."
[ -n "${SSH_CONNECTION:-}" ] && [ -w /dev/kvm ] || { echo 'Run over SSH on the designated KVM lab host' >&2; exit 1; }
VM_DIR=$(mktemp -d "$HOME/feedback-vm-XXXXXXXX")
export VM_DIR
cleanup() {
    sh lab/vm.sh down 24.04
    rm -rf -- "$VM_DIR"
}
trap cleanup EXIT
[ -z "$(ss -H -lnt '( sport = :22240 or sport = :22241 )')" ] || { echo 'Lab VM ports busy' >&2; exit 1; }
sh lab/vm.sh up 24.04 </dev/null
tar cf - lab/feedback/*.py lab/feedback/*.sh lab/feedback/*.js lab/feedback/*.json lab/feedback/*.y*ml \
    deploy/compose/nodered/Dockerfile deploy/compose/services/postgres.yaml deploy/compose/services/cache.yaml \
    lab/feedback/sightings.pl lab/feedback/requirements.txt deploy/compose/services/netdisco.yaml deploy/compose/netdisco/grants.sql \
    deploy/compose/netbox/Dockerfile deploy/compose/netbox/Dockerfile.dockerignore \
    deploy/compose/netbox/plugins.py deploy/compose/netbox/plugin-requirements.txt \
    deploy/compose/netbox/netops_netbox deploy/compose/netbox/scripts/netops.py \
    apps/automation/netops/sections.py packages/inventory/netops_inventory connectors |
    sh lab/vm.sh ssh 24.04 'mkdir feedback && cd feedback && tar xmf - && sudo sh lab/feedback/guest.sh'
