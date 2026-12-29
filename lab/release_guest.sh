#!/bin/sh
# Invoked by release.sh only, inside a newly provisioned disposable guest.
set -eu
umask 077
[ "$(cat /var/lib/cloud/data/instance-id)" = netops-24.04 ] && [ "$(systemd-detect-virt)" = kvm ] &&
    [ "$(id -un)" = netadmin ] && [ ! -e state ] && [ -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}" ] || exit 1
sudo apt-get -qq update
case ${1:-checks} in
    checks) set -- docker.io docker-compose-v2 docker-buildx restic shellcheck ;;
    install) set -- ;;
    *) exit 2 ;;
esac
# Ubuntu's newest packages, as on a server that is installed today. Every gate records which ones it ran with.
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -qq -y git python3-venv openssl "$@" >/dev/null
if [ "$#" -gt 0 ]; then sudo usermod -aG docker netadmin; fi
python3 -m venv "$HOME/.local"
"$HOME/.local/bin/pip" install -q --require-hashes --no-deps -r lab/requirements.txt
"$HOME/.local/bin/uv" sync --locked --all-packages --all-extras --quiet
