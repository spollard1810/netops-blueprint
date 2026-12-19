#!/bin/bash
# Oxidized post_store hook (empty environment apart from OX_*): archive one device through the
# single netops writer, then remove the plaintext. Non-zero exit means nothing was committed.
set -euo pipefail
umask 077
. /run/oxidized/hook.env
file=${OX_REPO_COMMITREF:-/var/lib/oxidized/${OX_NODE_GROUP:?}/${OX_NODE_NAME:?}}
netops --inventory /run/inventory/devices.yml --library /run/catalog archive-store "$OX_NODE_NAME" "$file"
rm -f -- "$file"
