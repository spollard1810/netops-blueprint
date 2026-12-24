#!/bin/sh
# Installs the whole platform on an empty Ubuntu server and then opens the onboarding screens (docs/setup.md).
#   sh setup.sh                  install, or continue where it stopped, then onboarding
#   sh setup.sh install          install or repair only
#   sh setup.sh check            only say whether this server is suitable; changes nothing
#   sh setup.sh onboard          only the onboarding screens
#   sh setup.sh restore FOLDER   make this empty server the one whose backups are in FOLDER
#   sh setup.sh upkeep           what the timer netops-upkeep runs every 15 minutes (tools/setup/upkeep.py)
# Run it as a normal user who may use sudo. Safe to run again at any time: what is done is skipped, nothing is reset.
# EDGE_LAN_ADDRESS=10.1.2.3 sh setup.sh   the address people open the web pages on, if the detected one is wrong
set -eu
cd "$(dirname "$0")"
# Logins for the services on this server must never go through a company proxy.
export no_proxy="127.0.0.1,localhost${no_proxy:+,$no_proxy}" NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"
action=${1:-all}
case $action in all|install|check|onboard|upkeep) ;; restore) folder=${2:?restore FOLDER} ;; *) sed -n '2,10p' "$0" >&2; exit 2 ;; esac
fail() { printf '\nStopped: %s\n' "$*" >&2; exit 1; }
say() { printf '== %s\n' "$*"; }
if [ "$(id -u)" = 0 ]; then as_root() { "$@"; }; else as_root() { sudo "$@"; }; fi

suitable() {
  [ -r /etc/os-release ] || fail 'this is not Ubuntu.'
  # shellcheck source=/dev/null
  . /etc/os-release
  case "$ID $VERSION_ID" in 'ubuntu 24.04'|'ubuntu 26.04') ;; *) fail "needs Ubuntu Server 24.04 or 26.04; this is $PRETTY_NAME." ;; esac
  [ "$(uname -m)" = x86_64 ] || fail "needs a 64-bit Intel or AMD server; this is $(uname -m)."
  [ -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}" ] || fail 'unset DOCKER_HOST and DOCKER_CONTEXT: everything is installed on this server.'
  # Only a first installation needs the free space and the ports.
  [ -e state/foundation/compose.env ] && return
  cpus=$(nproc) memory=$(awk '/MemTotal/{print int($2 / 1000000)}' /proc/meminfo) disk=$(df --output=avail -BG . | tail -1 | tr -dc 0-9)
  [ "$cpus" -ge 4 ] || fail "needs 4 CPUs, this server has $cpus."
  [ "$memory" -ge 15 ] || fail "needs 16 GB of memory, this server has $memory GB."
  [ "$disk" -ge 40 ] || fail "needs 40 GB of free disk here, there are $disk GB."
  used=$(ss -Hlnt | awk '{print $4}' | grep -oE ':(2222|300[01]|5000|8081|8443|800[1-6])$' | sort -u | tr -d ':' | xargs)
  [ -z "$used" ] || fail "these ports are already in use: $used. Use a server for this platform alone."
  for site in https://registry-1.docker.io/v2/ https://ghcr.io/v2/ https://docker.gitea.com/v2/ https://pypi.org/simple/pip/ https://github.com; do
    curl -s -o /dev/null -m 15 "$site" || fail "cannot reach $site. The installation downloads from there; ask for this address to be opened."
  done
}

packages() {
  if ! command -v docker > /dev/null || ! docker compose version > /dev/null 2>&1; then
    say 'Installing Docker from Ubuntu'
    as_root env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a sh -c \
      'apt-get -qq update && apt-get -qq -y --no-install-recommends install docker.io docker-buildx docker-compose-v2 git curl openssl openssh-client python3 > /dev/null'
  fi
  as_root systemctl enable --quiet --now docker
  if ! docker info > /dev/null 2>&1; then
    # Membership counts for new logins only; `sg` starts this script again with it.
    [ -z "${NETOPS_REJOINED:-}" ] || fail "$(id -un) cannot use Docker. Log out and in again, then repeat."
    as_root usermod -aG docker "$(id -un)"
    export NETOPS_REJOINED=1 NETOPS_FOLDER="${folder:-}"
    # shellcheck disable=SC2016 # expanded by the new shell
    exec sg docker -c 'sh setup.sh '"$action"' "$NETOPS_FOLDER"'
  fi
  version=$(docker compose version --short | tr -d v)
  [ "$(printf '2.30\n%s\n' "$version" | sort -V | head -1)" = 2.30 ] || fail "needs Docker Compose 2.30 or later, found $version."
}

tools() {
  # The same pinned uv the images use, and from uv.lock the libraries the installer needs. Nothing goes into the system.
  # Our own packages stay links to this folder: uv would not notice that a newer version changed them.
  uv=$(sed -n 's/^FROM \(ghcr.io[^ ]*uv:[^ ]*\) AS uv$/\1/p' deploy/runner/Dockerfile)
  mkdir -p state/bin
  if [ "$(cat state/bin/uv.from 2> /dev/null)" != "$uv" ]; then
    say 'Fetching the installer libraries'
    id=$(docker create -q "$uv" /uv)
    docker cp -q "$id:/uv" state/bin/uv
    docker rm "$id" > /dev/null
    printf '%s\n' "$uv" > state/bin/uv.from
  fi
  UV_PROJECT_ENVIRONMENT=$PWD/state/venv UV_PYTHON_INSTALL_DIR=$PWD/state/python UV_PYTHON_PREFERENCE=only-managed UV_NO_PROGRESS=1 \
    state/bin/uv sync --quiet --locked --no-dev --package netops-blueprint --extra setup
}

timer() {
  # Backups, renewals and alerts. As this user; its Docker membership counts for a service at once.
  as_root tee /etc/systemd/system/netops-upkeep.service > /dev/null << UNIT
[Unit]
Description=NetOps upkeep (tools/setup/upkeep.py)
Wants=network-online.target
After=docker.service network-online.target
[Service]
Type=oneshot
User=$(id -un)
WorkingDirectory=$PWD
ExecStart=/bin/sh setup.sh upkeep
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=8h
UNIT
  as_root tee /etc/systemd/system/netops-upkeep.timer > /dev/null << 'UNIT'
[Unit]
Description=NetOps upkeep every 15 minutes
[Timer]
OnBootSec=5min
OnUnitInactiveSec=15min
[Install]
WantedBy=timers.target
UNIT
  as_root systemctl daemon-reload
  as_root systemctl enable --quiet --now netops-upkeep.timer
}

if [ "$action" = upkeep ]; then
  PYTHONPATH=$PWD exec state/venv/bin/python -m tools.setup upkeep
fi
if [ "$action" != onboard ]; then
  suitable
  [ "$action" != check ] || { echo 'This server is suitable.'; exit 0; }
  packages
  tools
  timer
  if [ -z "${EDGE_LAN_ADDRESS:-}" ]; then
    EDGE_LAN_ADDRESS=$(ip -4 route get 1.1.1.1 2> /dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')
  fi
  export EDGE_LAN_ADDRESS
  # This replaces the script it was started from, so nothing here may follow it.
  [ "$action" != restore ] || PYTHONPATH=$PWD exec state/venv/bin/python -m tools.setup restore "$folder"
  PYTHONPATH=$PWD state/venv/bin/python -m tools.setup install
fi
[ "$action" != install ] || exit 0
[ -x state/venv/bin/python ] || fail 'nothing is installed yet: run sh setup.sh'
if [ ! -t 0 ] || [ ! -t 1 ]; then
  echo 'Continue in a terminal: sh setup.sh onboard'
  exit 0
fi
PYTHONPATH=$PWD exec state/venv/bin/python -m tools.setup onboard
