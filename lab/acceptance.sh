#!/bin/sh
# Every proof this repository has, on a lab host with Docker (docs/acceptance.md). Never against a company's devices.
#   sh lab/acceptance.sh offline   35 min  code, playbooks, rules, changes to an emulated switch, and the NetBox parts in a
#                                          throwaway NetBox
#   sh lab/acceptance.sh live      4 h     an empty Ubuntu server with the five lab switches: import, pushes, what somebody typed on a
#                                          switch, rollback, handover, a machine that is plugged in, moved and unplugged. Needs
#                                          /dev/kvm, 24 GB of memory and VEOS_IMAGE_DIR (docs/lab.md)
#   sh lab/acceptance.sh server    75 min  an empty Ubuntu server: install, apply, settings, Okta handoff, reboot. Needs /dev/kvm
#   sh lab/acceptance.sh release [ARCHIVE]   one clean candidate, mandatory software gates in new KVM guests, private JSON evidence
set -eu
cd "$(dirname "$0")/.."
step() { printf '\n######## %s\n' "$1"; shift; "$@" || { echo "ACCEPTANCE FAILED at: $*" >&2; exit 1; }; }
on() { sh lab/vm.sh ssh "$version" "$@"; }
proof() { on "cd netops && PYTHONPATH=. state/venv/bin/python -m lab.$*"; }
case ${1:-} in
  release) shift; exec sh lab/release.sh "$@" ;;
  offline)
    step 'Code, playbooks, services, unit tests, examples' sh automation/validate.sh all
    step 'Syslog: who changed what, one backup per change, a flood, rules of your own' sh lab/syslog_check.sh
    step 'Node-RED: sign-in, rights, webhooks, limits, a commit per deploy' sh lab/flows_check.sh
    step 'Changes to a switch while somebody else types on it' sh lab/write_check.sh
    step 'Inside NetBox: push safety, endpoints, imports, comparison' sh lab/netbox_checks.sh ;;
  live)
    version=24.04
    [ -s "${VEOS_IMAGE_DIR:-.}/hda.qcow2" ] || { echo 'VEOS_IMAGE_DIR: the folder of the reviewed vEOS image (docs/lab.md)' >&2; exit 1; }
    VM_CPUS=${VM_CPUS:-12} VM_MEMORY=${VM_MEMORY:-24576} sh lab/vm.sh up "$version"
    trap 'sh lab/vm.sh down "$version"' EXIT
    # A guest reaches what its host reaches. Not so the switches of a lab that runs on the host itself.
    on sudo ip route add blackhole 172.31.0.0/16
    sh lab/vm.sh put "$version"
    git archive HEAD inventory/onboarding.yml standards/contexts/site-lab.yml standards/contexts/site-lab-branch.yml \
      standards/contexts/site-lab-cisco.yml | on tar -xmf - -C netops
    tar -C "$VEOS_IMAGE_DIR" -cf - hda.qcow2 cdrom.iso | on 'mkdir veos && tar -xf - -C veos'
    step 'Install on an empty server' on 'cd netops && sh setup.sh install'
    step 'Five switches from SolarWinds are imported, read and backed up' proof live_setup /home/netadmin/veos
    step 'A device added in SolarWinds later follows by itself' on 'cd netops && VEOS_IMAGE_DIR=/home/netadmin/veos sh lab/onboard_live.sh'
    step 'Pushes, what somebody typed on a switch, a rejected line, dangerous changes' proof push_live
    step 'A change typed on a switch is listed; forms; missing details come back' proof base_live
    step 'Without Semaphore: what goes on, and coming back' proof controller_off
    step 'One port: show, restart, what is refused' proof actions_live
    step 'A new owner logs in and nothing of the company is left' proof handover_live
    step 'An Arista accepts the lines that connect it, and gives them back' proof connect_live
    step 'An Arista accepts every line of a starting configuration' proof starting_live
    step 'A switch read through CloudVision instead of SSH, and back' proof cloudvision_live
    step 'An endpoint that is plugged in, moved and unplugged' on 'cd netops && sh lab/endpoints_live.sh' ;;
  server)
    version=${VERSION:-24.04}
    sh lab/vm.sh up "$version"
    trap 'sh lab/vm.sh down "$version"' EXIT
    step 'Copy' sh lab/vm.sh put "$version"
    step 'Install on an empty server' on 'cd netops && sh setup.sh install'
    step 'What code that nobody reviewed finds in the check runner' proof ci_check
    step 'A change merged in Gitea reaches the server' proof apply_check
    step 'A setting: proposed, checked, merged, live; code is refused' proof settings_live
    step 'Okta: name, request, check, sign-ins, roles, off and on' proof okta_check
    step 'Everything comes back after a restart' sh lab/vm.sh reboot "$version"
    # shellcheck disable=SC2016 # expanded on the server
    step 'And reports no problem' on 'cd netops && for n in $(seq 60); do
      said=$(sh automation/foundation.sh status 2>&1) && exit 0; sleep 10; done; echo "$said" | tail -n 1; exit 1' ;;
  *) sed -n '2,10p' "$0" >&2; exit 2 ;;
esac
printf '\nACCEPTANCE PASSED: %s\n' "$1"
