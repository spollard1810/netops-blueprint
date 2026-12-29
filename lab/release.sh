#!/bin/sh
# Host side only: transport between new, sequential KVM guests. No host Docker or platform credentials.
#   sh lab/release.sh             the commit checked out here
#   sh lab/release.sh ARCHIVE     another one: what `sh automation/release-tree.sh` prints in its checkout (docs/lab.md)
set -eu
archive=${1:+$(realpath "$1")}
cd "$(dirname "$0")/.."
umask 077
[ -n "${SSH_CONNECTION:-}" ] && [ -w /dev/kvm ] && [ -z "${VM_PROXY:-}" ] || {
    echo 'Use SSH to the dedicated KVM lab host without VM_PROXY.' >&2; exit 2;
}
exec 9>"$HOME/.netops-release.lock"
flock -n 9 || { echo 'Release already running' >&2; exit 2; }
port=${VM_PORT:-22240} # and the next one (lab/vm.sh)
listeners=$(ss -H -lnt "( sport = :$port or sport = :$((port + 1)) )")
[ -z "$listeners" ] || { echo 'Lab VM ports busy' >&2; exit 2; }
report=$(mktemp -d "$HOME/netops-evidence-XXXXXXXX")
VM_DIR=$(mktemp -d "$HOME/netops-release-XXXXXXXX")
export VM_DIR
vm() { sh lab/vm.sh "$1" 24.04; }
on() { sh lab/vm.sh ssh 24.04 "$@"; }
cleanup() {
    vm down || return 1
    rm -rf -- "$VM_DIR"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
# What goes in is one archive of one commit: every guest comes from it, and the verdict names that commit.
judge=$VM_DIR/judge
mkdir -p "$judge/lab"
if [ -n "$archive" ]; then
    cp "$archive" "$judge/source.tar"
else
    changed=$(git status --porcelain)
    [ -z "$changed" ] || { echo 'Commit or remove local changes first: the evidence names a commit.' >&2; exit 2; }
    sh automation/release-tree.sh > "$judge/source.tar"
fi
commit=$(git get-tar-commit-id < "$judge/source.tar") || { echo 'The archive does not name the commit it was made from.' >&2; exit 2; }
# The verdict is made by this folder's own judge, not by the candidate's. Copied first, so nothing changes it meanwhile.
cp lab/release.sh lab/vm.sh lab/release_gate.py lab/release_evidence.py "$judge/lab/"
sh lab/vm.sh image 24.04 > "$judge/image"
echo "Release evidence of commit $commit: $report/release.json"
fresh() {
    vm up </dev/null
    # shellcheck disable=SC2016 # commands run inside the VM
    on 'set -eu; test "$(cat /var/lib/cloud/data/instance-id)" = netops-24.04; test "$(systemd-detect-virt)" = kvm; mkdir -m 700 results; command -v git >/dev/null || (sudo apt-get -qq update && sudo apt-get install -qy git >/dev/null)'
}
clone() {
    # Delete the symbolic HEAD before its referent. A single-branch fetch refspec may leave it dangling.
    on 'set -eu; umask 077; cat >candidate.bundle; umask 022
        git clone -q -b main --single-branch --no-tags candidate.bundle netops
        cd netops
        git remote set-head origin --delete
        git remote remove origin
        git fsck --full --strict --no-reflogs' < "$VM_DIR/candidate.bundle"
}
prepare() {
    on "cd netops && sh lab/release_guest.sh ${1:-checks}" </dev/null
}
# A zero exit alone is insufficient. The guest must also supply new, gate-specific evidence.
gate() {
    echo "== $1"
    if ! on "cd netops && PATH=\"\$PWD/.venv/bin:\$HOME/.local/bin:\$PATH\" .venv/bin/python -m lab.release_gate $1" </dev/null; then
        echo "Not passed: $1" >&2
        : > "$report/$1.failed"
    fi
    if ! on "cat results/$1.json" > "$report/$1.json"; then
        echo "Missing evidence: $1" >&2
        rm -f "$report/$1.json"
        : > "$report/$1.failed"
    fi
}
verdict() {
    status=0
    tar -C "$VM_DIR" -cf - judge | on 'tar -xmf -'
    on 'cd judge && python3 -m lab.release_gate report' </dev/null || status=1
    on 'cat results/release.json' > "$report/release.json"
    [ -s "$report/release.json" ] && [ "$status" = 0 ]
}
# Only the export gate sees a source tree. Every subsequent guest clones that exact artifact.
fresh
# The management host stages only the source archive. Its Git history and credentials never enter a guest.
on 'mkdir -m 700 netops && cd netops && tar -xmf -' < "$judge/source.tar"
on 'cd netops && git init -q -b main && git add -f . && git -c user.name=Candidate -c user.email=candidate@example.invalid commit -qm Candidate'
prepare
gate export
if [ -e "$report/export.failed" ] || ! on 'test -s candidate.bundle && cat candidate.bundle' > "$VM_DIR/candidate.bundle"; then
    on 'touch results/export.failed' </dev/null
    verdict || :
    exit 1
fi
vm down
fresh
clone
prepare
for name in unit pins ruff shell yaml domain browser integration credentials lock sources ansible tofu compose syslog receiver flows netbox write; do gate "$name"; done
if on 'cd browser-export && tar cf - approved_lab.json proposal.yml renamed.json renamed.yml' > "$VM_DIR/browser.tar"; then
    mv "$VM_DIR/browser.tar" "$VM_DIR/exported.tar"
fi
vm down
fresh
clone
prepare
gate capacity
vm down
fresh
clone
prepare
gate origin
if on 'test -d recovery && tar cf - recovery' > "$VM_DIR/recovery.tar"; then
    mv "$VM_DIR/recovery.tar" "$VM_DIR/backup.tar"
fi
vm down
fresh
clone
prepare
if [ -f "$VM_DIR/backup.tar" ]; then on 'tar xmf -' < "$VM_DIR/backup.tar"; fi
gate spare
vm down
fresh
clone
prepare install
if [ -f "$VM_DIR/exported.tar" ]; then on 'mkdir -m 700 browser-export && cd browser-export && tar xmf -' < "$VM_DIR/exported.tar"; fi
gate before
vm reboot
gate after
gate controller
# Last: it writes to the installed Gitea, and two runs of the checks wait for each other.
gate ci
# Aggregate in a clean clone. No mutable installation, setup secrets or credentials are inputs to the verdict.
vm down
fresh
clone
tar -C "$report" -cf "$VM_DIR/evidence.tar" .
on 'cd results && tar xmf -' < "$VM_DIR/evidence.tar"
cp "$VM_DIR/candidate.bundle" "$report/candidate.bundle"
verdict
