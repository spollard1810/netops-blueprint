#!/bin/sh
# Called by netops-update.service after its fast-forward-only merge: verify the signed revision, then
# start it with the same command an operator uses (automation/foundation.sh up).
set -eu
cd "$(dirname "$0")/.."
: "${STATE_DIRECTORY:?run via netops-update.service}"
stamp=$STATE_DIRECTORY/revision
revision=$(git rev-parse HEAD)
[ "$revision" = "$(git rev-parse origin/main)" ] || { echo 'Local release diverged' >&2; exit 1; }
[ -z "$(git status --porcelain --untracked-files=normal)" ] || { echo 'Dirty deployment clone' >&2; exit 1; }
if [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$revision" ]; then exit 0; fi
git verify-commit "$revision"
sh automation/foundation.sh up
printf '%s\n' "$revision" > "$stamp.next"
mv "$stamp.next" "$stamp"
