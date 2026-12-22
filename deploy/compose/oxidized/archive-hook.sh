#!/bin/bash
# Oxidized post_store hook (empty environment apart from OX_*): archive one device through the
# single netops writer (and, with OBSERVED_REMOTE, publish its managed lines), then remove the
# plaintext. Non-zero exit: the archive commit failed, or it succeeded and the observed publish did not.
set -euo pipefail
umask 077
. /run/oxidized/hook.env
file=${OX_REPO_COMMITREF:-/var/lib/oxidized/${OX_NODE_GROUP:?}/${OX_NODE_NAME:?}}
netops --inventory /run/inventory/devices.yml --library /run/catalog archive-store "$OX_NODE_NAME" "$file"
rm -f -- "$file"
