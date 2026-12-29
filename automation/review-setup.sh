#!/bin/sh
# One-time plumbing for the observed state and NetBox config views; safe to run again (tools/review_setup.py):
# observed-state repository, Oxidized's deploy key and OBSERVED_REMOTE, the read-only reader account and its token,
# NetBox's "Observed state" and "Standards" data sources, and the Gitea push webhooks that make NetBox sync them
# (no NetBox timer: see tools/review_setup.py).
#   sh automation/review-setup.sh
# Then `sh automation/foundation.sh up` (Oxidized picks up OBSERVED_REMOTE and the key),
# `sh automation/gitea-objects.sh plan` (branch protection) and `sh automation/standards-objects.sh plan`.
# Reads: state/foundation/compose.env, state/foundation/admin/gitea-token-admin, state/foundation/admin/netbox-token.
set -eu
cd "$(dirname "$0")/.."
env_file=state/foundation/compose.env
for file in "$env_file" state/foundation/admin/gitea-token-admin state/foundation/admin/netbox-token; do
  [ -s "$file" ] || { echo "Missing $file. Run automation/foundation.sh init/up first." >&2; exit 1; }
done
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$env_file")
umask 077
dc() { docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml "$@"; }
# The read-only account and its token come from the Gitea CLI (an API token would need the admin scope).
reader=netops-observer
reader_token=state/foundation/admin/gitea-token-observed
if [ ! -s "$reader_token" ]; then
  dc exec -T --user git gitea gitea admin user list | awk 'NR > 1 {print $2}' | grep -qx "$reader" ||
    dc exec -T --user git gitea gitea admin user create --username "$reader" --email "$reader@localhost" \
      --random-password --must-change-password=false >/dev/null
  dc exec -T --user git gitea gitea admin user generate-access-token --username "$reader" \
    --token-name "observed-read-$(date +%s)" --scopes read:repository --raw > "$reader_token"
  echo "created $reader and saved its token to $reader_token"
fi
# Oxidized's write key for that repository. An empty file is the "not published" placeholder Compose needs before.
key=state/oxidized/secrets/observed-key
if [ ! -s "$key" ]; then
  mkdir -p "$(dirname "$key")"
  rm -f "$key.new" "$key.new.pub"
  ssh-keygen -q -t ed25519 -N '' -C oxidized-observed -f "$key.new"
  mv "$key.new.pub" "$key.pub"
  (umask 077; cat "$key.new" > "$key") # in place: it is mounted in Oxidized
  rm "$key.new"
  echo "created $key"
fi
secrets=$(mktemp)
trap 'rm -f "$secrets"' EXIT
printf 'GITEA_TOKEN=%s\nNETBOX_TOKEN=%s\n' "$(cat state/foundation/admin/gitea-token-admin)" \
  "$(cat state/foundation/admin/netbox-token)" > "$secrets"
docker compose -p "$project" --env-file "$env_file" -f deploy/compose/compose.yaml run --rm --no-deps -T \
  --user "$(id -u):$(id -g)" -v "$PWD:/repo" -w /repo -e PYTHONPATH=/repo -e HOME=/tmp \
  -e NETOPS_GITEA=http://gitea:3000 -e NETBOX_INTERNAL=http://netbox:8080 --env-from-file "$secrets" \
  --entrypoint python runner -m tools.review_setup
# What NetBox keeps and its API cannot delete: an already scheduled recurring sync even after sync_interval is cleared, and files
# from before a rule left them out (IGNORE in tools/review_setup.py). One that something in NetBox uses stays.
said=$(dc exec -T netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py shell -c '
from core.models import DataFile, DataSource, Job
from django.apps import apps
stale = Job.objects.filter(name="Synchronization", status="scheduled", object_id__in=DataSource.objects.filter(
    sync_interval__isnull=True).values_list("pk", flat=True))
print(f"removed {stale.count()} timer-based data source sync(s)")
for job in stale: job.delete()
used = {pk for model in apps.get_models() if hasattr(model, "data_file_id")
    for pk in model.objects.values_list("data_file_id", flat=True)}
files = DataFile.objects.filter(source__name="Standards").select_related("source").defer("data")
left = [file.pk for file in files if file.source._ignore(file.path) and file.pk not in used]
DataFile.objects.filter(pk__in=left).delete()
print(f"removed {len(left)} files the standard does not need")')
[ "$(echo "$said" | grep -c '^removed [0-9]')" = 2 ] || { echo "NetBox was not cleaned up: $said" >&2; exit 1; }
echo "$said" | grep '^removed [0-9]'
