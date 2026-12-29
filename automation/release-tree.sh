#!/bin/sh
# Internal input for export.sh and lab/vm.sh put. Not a release: only export.sh scans and seals it.
set -eu
cd "$(dirname "$0")/.."
# Exclude whole installation directories, including future inventories and camera or diagnostic profiles.
# Keep packages/inventory, examples, platform defaults and the synthetic lab.
exec git archive --format=tar HEAD -- . ':!inventory' ':!changes' ':!state' ':!lab/generated' \
    ':!automation/access.yml' ':!standards/contexts/site-*' ':!standards/contexts/role-*' ':!standards/contexts/model-*' \
    ':!artifacts' ':!secrets' ':!*.private.yml' ':!*.env' ':!.env*'
