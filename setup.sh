#!/bin/sh
# Installs the whole platform on an empty Ubuntu server and then opens the onboarding screens (docs/start.md).
#   sh setup.sh                  install, or continue where it stopped, then onboarding
#   sh setup.sh install          install or repair only
#   sh setup.sh check            only say whether this server is suitable; changes nothing
#   sh setup.sh onboard          only the onboarding screens
#   RELEASE_URL=... sh setup.sh upgrade    fetch work Git main, have it approved, back everything up, install it
#   sh setup.sh rollback         back to a backup made before an upgrade; shows them first
#   sh setup.sh address NAME [CERTIFICATE KEY]    open the web pages by this name instead of the server's number
#   sh setup.sh apply            after a pull request was merged in Gitea: make this server match it
#   sh setup.sh access           the same for people and roles only (automation/access.yml), quicker
#   sh setup.sh push-login [FILE]   verified fingerprints and switch login for configuration pushes (docs/intent-push.md)
#   sh setup.sh template-password NAME    a password the configuration templates name, for example tacacs
#   sh setup.sh connect-config KIND [VRF]  print the SNMP and syslog lines for a switch in use, with passwords; KIND: ios, nxos, eos, aoscx, aos (docs/start.md)
#   sh setup.sh starting-config NAME      print the first configuration of a new switch, with passwords (docs/new-switch.md)
#   sh setup.sh okta sheet|check|on|off|status    sign in with Okta (docs/okta.md)
#   sh setup.sh github URL|off|status      private GitHub Enterprise after acceptance (docs/settings.md)
#   sh setup.sh flows            add Node-RED, for flows between systems (docs/flows.md)
#   sh setup.sh restore FOLDER   make this empty server the one whose backups are in FOLDER
#   sh setup.sh upkeep           what the timer netops-upkeep runs every 15 minutes (tools/setup/upkeep.py)
# Run it as a normal user who may use sudo. Safe to run again at any time: what is done is skipped, nothing is reset.
# EDGE_LAN_ADDRESS=10.1.2.3 sh setup.sh   the address people open the web pages on, if the detected one is wrong
# HTTPS_PROXY=http://proxy.example.com:3128 NO_PROXY=.example.com sh setup.sh   behind a web proxy; needed once, it is kept
set -eu
cd "$(dirname "$0")"
kept() { [ ! -f state/foundation/compose.env ] || sed -n "s/^$1=//p" state/foundation/compose.env; }
proxy=${HTTPS_PROXY:-${https_proxy:-$(kept NETOPS_PROXY)}}
# Everything inside the company stays direct: private addresses, this platform, and what NO_PROXY names.
inside=127.0.0.1,localhost,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,.netops.internal
NO_PROXY=${NO_PROXY:-${no_proxy:-$(kept NETOPS_NO_PROXY)}}
case $NO_PROXY in "$inside"*) ;; *) NO_PROXY=$inside${NO_PROXY:+,$NO_PROXY} ;; esac
export NO_PROXY no_proxy="$NO_PROXY"
[ -z "$proxy" ] || export HTTPS_PROXY="$proxy" https_proxy="$proxy" HTTP_PROXY="$proxy" http_proxy="$proxy"
action=${1:-all}
case $action in all|install|check|onboard|upkeep|upgrade|rollback|apply|address|okta|access|push-login|flows|github|sync) ;; template-password|starting-config|connect-config) : "${2:?$1 NAME}" ;; restore) folder=${2:?restore FOLDER} ;; *) sed -n '2,23p' "$0" >&2; exit 2 ;; esac
fail() { printf '\nStopped: %s\n' "$*" >&2; exit 1; }
say() { printf '== %s\n' "$*"; }
root=sudo
[ "$(id -u)" != 0 ] || root=
as_root() { $root "$@"; }

# `docker compose run --env-from-file` (automation/*.sh) came with Compose 2.34; it builds with buildx, from 0.17 on.
recent() {
  for tool in compose:2.34 buildx:0.17; do
    name=${tool%:*} least=${tool#*:}
    have=$(docker "$name" version 2> /dev/null | grep -oE '[0-9]+(\.[0-9]+)+' | head -1)
    [ -n "$have$*" ] || continue # not there: `packages` installs it
    [ "$(printf '%s\n' "$least" "$have" | sort -V | head -1)" = "$least" ] ||
      fail "needs Docker $name $least or later, this server has ${have:-none}. Ubuntu's: sudo apt-get install docker-$name$([ "$name" = buildx ] || echo -v2)"
  done
}

suitable() {
  [ -r /etc/os-release ] || fail 'this is not Ubuntu.'
  # shellcheck source=/dev/null
  . /etc/os-release
  case "$ID $VERSION_ID" in 'ubuntu 24.04'|'ubuntu 26.04') ;; *) fail "needs Ubuntu Server 24.04 or 26.04; this is $PRETTY_NAME." ;; esac
  [ "$(uname -m)" = x86_64 ] || fail "needs a 64-bit Intel or AMD server; this is $(uname -m)."
  [ -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}" ] || fail 'unset DOCKER_HOST and DOCKER_CONTEXT: everything is installed on this server.'
  command -v curl > /dev/null || fail 'curl is missing. Install it first: sudo apt-get install curl'
  ! command -v docker > /dev/null || recent
  # The containers read these folders, each as a user of its own. A clone made with umask 077 is closed to them.
  closed=$(find . deploy automation catalog inventory standards tools -maxdepth 0 ! -perm -005 2> /dev/null | xargs)
  [ -z "$closed" ] || fail "the services cannot read this folder (closed: $closed). Open it, it holds no passwords; state/ stays closed:
  chmod o+rx . && chmod -R o+rX deploy automation catalog inventory standards tools"
  # Only a first installation needs the free space and the ports. A restore that was cut off has used some already.
  if [ -e state/foundation/compose.env ] || [ -e state/restoring.json ]; then return; fi
  cpus=$(nproc) memory=$(awk '/MemTotal/{print int($2 / 1000000)}' /proc/meminfo) disk=$(df --output=avail -BG . | tail -1 | tr -dc 0-9)
  [ "$cpus" -ge 4 ] || fail "needs 4 CPUs, this server has $cpus."
  [ "$memory" -ge 15 ] || fail "needs 16 GB of memory, this server has $memory GB."
  [ "$disk" -ge 40 ] || fail "needs 40 GB of free disk here, there are $disk GB."
  used=$(ss -Hlnt | awk '{print $4}' | grep -oE ':(2222|300[01]|5000|8081|8443|800[1-7])$' | sort -u | tr -d ':' | xargs)
  [ -z "$used" ] || fail "these ports are already in use: $used. Use a server for this platform alone."
  for site in https://registry-1.docker.io/v2/ https://ghcr.io/v2/ https://docker.gitea.com/v2/ https://pypi.org/simple/pip/ \
    https://files.pythonhosted.org https://github.com https://registry.opentofu.org http://deb.debian.org; do
    code=0
    curl -s -o /dev/null -m 15 --retry 3 --retry-delay 5 --retry-all-errors "$site" || code=$?
    [ "$code" != 60 ] || fail "$site shows a certificate this server does not trust. Add your company's certificate authority first: docs/server.md, Company certificates."
    [ "$code" = 0 ] || fail "cannot reach $site. The installation downloads from there: have it opened, or name your proxy (HTTPS_PROXY=http://... sh setup.sh)."
  done
  sh automation/galaxy.sh check || fail 'the Ansible collections cannot be downloaded. Check the approved source: docs/server.md, Ansible collection recovery.'
}

# Runs a command that restarts Docker, and with it every job here: on an installed server while none is at work on a switch.
restarts() {
  if [ -f state/foundation/compose.env ] && docker info > /dev/null 2>&1; then
    sh automation/foundation.sh idle $root "$@"
  else
    as_root "$@"
  fi
}

packages() {
  if ! command -v docker > /dev/null || ! docker compose version > /dev/null 2>&1 || ! docker buildx version > /dev/null 2>&1; then
    say 'Installing Docker from Ubuntu'
    restarts env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a ${proxy:+"http_proxy=$proxy" "https_proxy=$proxy"} sh -c \
      'apt-get -qq update && apt-get -qq -y --no-install-recommends install docker.io docker-buildx docker-compose-v2 git curl openssl openssh-client python3 > /dev/null'
  fi
  unit=/etc/systemd/system/docker.service.d/netops-proxy.conf
  if [ -n "$proxy" ]; then
    want=$(printf '[Service]\nEnvironment="HTTPS_PROXY=%s" "HTTP_PROXY=%s" "NO_PROXY=%s"' "$proxy" "$proxy" "$NO_PROXY")
    if [ "$(cat "$unit" 2> /dev/null)" != "$want" ]; then
      as_root mkdir -p "${unit%/*}"
      printf '%s\n' "$want" | as_root tee "$unit" > /dev/null
      as_root systemctl daemon-reload
      as_root systemctl reset-failed docker 2> /dev/null || true
      restarts systemctl restart docker
      # What was running comes back by itself, but not at once; the next step already asks Gitea.
      waits=0
      while [ "$waits" -lt 60 ] && [ -n "$(as_root docker ps -q --filter health=starting)" ]; do
        waits=$((waits + 1))
        sleep 5
      done
    fi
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
  recent all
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
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    state/bin/uv sync --quiet --locked --no-dev --package netops-blueprint --extra setup
}

timer() {
  known=
  for unit in netops-upkeep netops-settings; do
    [ ! -e "/etc/systemd/system/$unit.timer" ] || [ ! -e state/installed ] || known="$known $unit"
  done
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
  # Merged settings go on top of the code, and proposals get their check (tools/setup/yours.py).
  as_root tee /etc/systemd/system/netops-settings.service > /dev/null << UNIT
[Unit]
Description=NetOps settings (tools/setup/yours.py)
Wants=network-online.target
After=docker.service network-online.target
[Service]
Type=oneshot
User=$(id -un)
WorkingDirectory=$PWD
ExecStart=/bin/sh setup.sh sync
TimeoutStartSec=1h
UNIT
  as_root tee /etc/systemd/system/netops-settings.timer > /dev/null << 'UNIT'
[Unit]
Description=NetOps settings every minute
[Timer]
OnBootSec=3min
OnUnitInactiveSec=1min
[Install]
WantedBy=timers.target
UNIT
  as_root systemctl daemon-reload
  # One that somebody switched off stays off.
  for unit in netops-upkeep netops-settings; do
    case " $known " in
      *" $unit "*)
        { systemctl is-enabled --quiet "$unit.timer" && systemctl is-active --quiet "$unit.timer"; } ||
          say "$unit.timer is switched off and stays off. To switch it on: sudo systemctl enable --now $unit.timer" ;;
      *) as_root systemctl enable --quiet --now "$unit.timer" ;;
    esac
  done
}

# Whether an installation was completed here once (tools/setup/install.py, in_use). Until then the timers have nothing to
# look after or to back up.
used() { [ -e state/installed ] || [ -e state/onboarding.json ]; }

case $action in upkeep|sync) used || exit 0; PYTHONPATH=$PWD exec state/venv/bin/python -m tools.setup "$action" ;; esac
case $action in address|okta|access|push-login|template-password|starting-config|connect-config|flows|github)
  [ -x state/venv/bin/python ] || fail 'nothing is installed yet: run sh setup.sh'
  PYTHONPATH=$PWD exec state/venv/bin/python -m tools.setup "$@" ;;
esac
if [ "$action" = apply ]; then
  [ -x state/venv/bin/python ] || fail 'nothing is installed yet: run sh setup.sh'
  PYTHONPATH=$PWD state/venv/bin/python -m tools.setup merged
  exec sh setup.sh install # finished parts are skipped, changed ones are applied
fi
if [ "$action" = upgrade ]; then
  [ -x state/venv/bin/python ] || fail 'nothing is installed yet: run sh setup.sh'
  PYTHONPATH=$PWD state/venv/bin/python -m tools.setup fetch
  exec sh setup.sh install # the script of the new version
fi
if [ "$action" != onboard ]; then
  suitable
  [ "$action" != check ] || { echo 'This server is suitable.'; exit 0; }
  packages
  tools
  timer
  if [ -z "${EDGE_LAN_ADDRESS:-}" ]; then
    EDGE_LAN_ADDRESS=$(ip -4 route get 1.1.1.1 2> /dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')
    # No way out of this network at all: the first address that is not Docker's.
    [ -n "$EDGE_LAN_ADDRESS" ] ||
      EDGE_LAN_ADDRESS=$(ip -4 -o addr show scope global | awk '$2 !~ /^(docker|br-|veth)/ {sub("/.*", "", $4); print $4; exit}')
  fi
  export EDGE_LAN_ADDRESS
  # This replaces the script it was started from, so nothing here may follow it.
  [ "$action" != restore ] || PYTHONPATH=$PWD exec state/venv/bin/python -m tools.setup restore "$folder"
  [ "$action" != rollback ] || PYTHONPATH=$PWD exec state/venv/bin/python -m tools.setup rollback
  PYTHONPATH=$PWD state/venv/bin/python -m tools.setup install
fi
[ "$action" != install ] || exit 0
used || fail 'nothing is installed yet, or not all of it: run sh setup.sh'
if [ ! -t 0 ] || [ ! -t 1 ]; then
  echo 'Continue in a terminal: sh setup.sh onboard'
  exit 0
fi
PYTHONPATH=$PWD exec state/venv/bin/python -m tools.setup onboard
