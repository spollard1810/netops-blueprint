#!/bin/sh
# One-time plumbing for the Plan / Push buttons in NetBox (tools/push_setup.py): the Semaphore service account
# `netbox` and its token for NetBox. Run on the platform host after `foundation.sh up`; safe to run again.
# Then: sh automation/semaphore-objects.sh plan/apply (adds `netbox` to both projects) and
#       sh automation/netbox-access.sh plan/apply (who may press the buttons).
set -eu
cd "$(dirname "$0")/.."
[ -s state/foundation/admin/semaphore-token ] || { echo 'Missing state/foundation/admin/semaphore-token.' >&2; exit 1; }
exec python3 tools/push_setup.py
