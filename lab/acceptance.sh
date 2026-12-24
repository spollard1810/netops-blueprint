#!/bin/sh
# Every proof this repository has, on a lab host with Docker (docs/acceptance.md). Never against a company's devices.
#   sh lab/acceptance.sh offline   10 min  code, playbooks, rules, and the NetBox parts in a throwaway NetBox
#   sh lab/acceptance.sh live      90 min  the five lab switches and the installation in this folder: import, pushes, rollback,
#                                          handover, a machine that is plugged in, moved and unplugged
#   sh lab/acceptance.sh server    75 min  an empty Ubuntu server: install, apply, settings, Okta handoff, reboot. Needs /dev/kvm
set -eu
cd "$(dirname "$0")/.."
step() { printf '\n######## %s\n' "$1"; shift; "$@" || { echo "ACCEPTANCE FAILED at: $*" >&2; exit 1; }; }
python=${PYTHON:-$([ -x state/venv/bin/python ] && echo state/venv/bin/python || echo python3)}
case ${1:-} in
  offline)
    step 'Code, playbooks, services, unit tests, examples' env REQUIRE_DOCKER=1 sh automation/validate.sh all
    step 'Syslog: who changed what, one backup per change, rules of your own' sh lab/syslog_check.sh
    step 'Node-RED: sign-in, rights, webhooks, limits, a commit per deploy' sh lab/flows_check.sh
    step 'Inside NetBox: push safety, endpoints, imports, comparison' sh lab/netbox_checks.sh ;;
  live)
    [ -s state/lab/switch_known_hosts ] || { echo 'No lab switches here: docs/lab.md' >&2; exit 1; }
    step 'A device added in SolarWinds is imported, polled and backed up by itself' sh lab/onboard_live.sh
    step 'Pushes, a rejected line, dangerous changes, on five switches' env PYTHONPATH=. "$python" -m lab.push_live
    step 'One port: show, describe, restart, power, cable' env PYTHONPATH=. "$python" -m lab.actions_live
    step 'A new owner logs in and nothing of the company is left' env PYTHONPATH=. "$python" -m lab.handover_live
    step 'An Arista accepts every line of a starting configuration' env PYTHONPATH=. "$python" -m lab.starting_live
    step 'A switch read through CloudVision instead of SSH, and back' env PYTHONPATH=. "$python" -m lab.cloudvision_live
    step 'An endpoint that is plugged in, moved and unplugged' sh lab/endpoints_live.sh ;;
  server)
    version=${VERSION:-24.04}
    on() { sh lab/vm.sh ssh "$version" "$@"; }
    sh lab/vm.sh up "$version"
    trap 'sh lab/vm.sh down "$version"' EXIT
    step 'Copy' sh lab/vm.sh put "$version"
    step 'Install on an empty server' on 'cd netops && sh setup.sh install'
    step 'A change merged in Gitea reaches the server' on 'cd netops && PYTHONPATH=. state/venv/bin/python -m lab.apply_check'
    step 'A setting: proposed, checked, merged, live; code is refused' on 'cd netops && PYTHONPATH=. state/venv/bin/python -m lab.settings_live'
    step 'Okta: name, request, check, sign-ins, roles, off and on' on 'cd netops && PYTHONPATH=. state/venv/bin/python -m lab.okta_check'
    step 'Everything comes back after a restart' sh lab/vm.sh reboot "$version"
    # shellcheck disable=SC2016 # expanded on the server
    step 'And reports no problem' on 'cd netops && for n in $(seq 60); do
      bad=$(docker ps -a --format "{{.Names}} {{.Status}}" | grep netops-poc | grep -vE "\(healthy\)|Exited \(0\)|health-1 Up" || true)
      [ -n "$bad" ] || exit 0; sleep 10; done; echo "$bad"; exit 1' ;;
  *) sed -n '2,7p' "$0" >&2; exit 2 ;;
esac
printf '\nACCEPTANCE PASSED: %s\n' "$1"
