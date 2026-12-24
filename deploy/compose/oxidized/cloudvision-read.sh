#!/bin/bash
# One Arista switch as CloudVision knows it: cloudvision-read NAME. Called by input/cloudvision.rb.
set -euo pipefail
login=/run/oxidized/cloudvision.env
[ -s "$login" ] || { echo 'no CloudVision login stored: sh setup.sh onboard, step CloudVision' >&2; exit 1; }
# shellcheck source=/dev/null
. "$login"
export NETOPS_MAPPINGS=/srv/settings/mappings
exec netops --inventory /srv/inventory/devices.yml cloudvision-config "$1"
