# NetBox with its plugins (plugins.py): netbox-config-diff, used read-only (compares each device's rendered standard
# with the observed standard scope), NetBox Branching, and netops_netbox (branch-only intent edits, branch preview,
# Plan/Push scripts that start the Semaphore job). NetBox itself never logs in to a device.
# Packages come only from plugin-requirements.txt (exact versions and hashes; NetBox's own packages are never
# changed: `uv pip check` must pass). netops_netbox is plain source: the plugin directory, plus sections.py copied
# from the push job's package so the branch preview and the push compute the same lines.
# Build from the repository root (Dockerfile.dockerignore limits the context). Upgrading NetBox: bump the base,
# regenerate plugin-requirements.txt (its header has the command), rebuild.
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM netboxcommunity/netbox:v4.7-5.1.2@sha256:47211a3e66519a48262ad8260457cc9b873d1d64bbf841922c5d77296c75e716
COPY --from=uv /uv /usr/local/bin/uv
COPY deploy/compose/netbox/plugin-requirements.txt /tmp/plugin-requirements.txt
COPY deploy/compose/netbox/plugins.py /etc/netbox/config/plugins.py
COPY deploy/compose/netbox/netops_netbox /opt/netbox/netbox/netops_netbox
COPY apps/automation/netops/sections.py /opt/netbox/netbox/netops_netbox/sections.py
# Shared code of the background endpoint sync (netops_netbox/jobs.py).
COPY packages/inventory/netops_inventory /opt/netbox/netbox/netops_inventory
COPY connectors /opt/netbox/netbox/connectors
# The device list (netops_netbox/device_list.py): a new volume takes over this directory's owner and mode.
RUN install -d -m 2775 -g root /srv/inventory
COPY deploy/compose/netbox/scripts/netops.py /opt/netbox/netbox/scripts/netops.py
RUN --mount=type=secret,id=company-ca,target=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt uv pip install --no-cache --python /opt/netbox/venv/bin/python --require-hashes --no-deps \
      -r /tmp/plugin-requirements.txt \
 && uv pip check --python /opt/netbox/venv/bin/python \
 && rm /usr/local/bin/uv /tmp/plugin-requirements.txt \
 # The plugin's migration copies its ConfigDiffScript into SCRIPTS_ROOT of whichever container migrates first; bake it
 # into the image so the web and worker containers both have it after every recreate.
 && cp /opt/netbox/venv/lib/python3*/site-packages/netbox_config_diff/scripts/config_diff.py /opt/netbox/netbox/scripts/ \
 # On an empty database that migration writes the file again, as NetBox's own user (group root).
 && chmod 664 /opt/netbox/netbox/scripts/config_diff.py \
 && SECRET_KEY=build-only-not-a-secret-0123456789012345678901234567890123456789 \
    /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py collectstatic --no-input >/dev/null
