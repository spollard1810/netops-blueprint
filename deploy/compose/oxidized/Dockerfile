# Oxidized upstream (Debian 13 trixie-slim, ruby from Debian) plus the netops archive hook.
# Build context is the repository root; only the files named in Dockerfile.dockerignore are sent.
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM oxidized/oxidized:1.0.0@sha256:ea9c44f0472707afdec8bb00ab8a7dafd7269604d5d77cd775c574f91690025c
USER root
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock .python-version /tmp/src/
COPY packages/inventory /tmp/src/packages/inventory
COPY connectors /tmp/src/connectors
COPY apps/automation /tmp/src/apps/automation
# Same dependency source as the runner: uv.lock only.
ENV UV_PYTHON_INSTALL_DIR=/opt/netops/python UV_PROJECT_ENVIRONMENT=/opt/netops/venv \
    UV_NO_CACHE=1 UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy
RUN --mount=type=secret,id=company-ca,target=/etc/ssl/certs/ca-certificates.crt \
    cd /tmp/src \
    && SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt uv sync --locked --no-dev --no-editable --package netops-blueprint \
    && rm -rf /tmp/src /usr/local/bin/uv \
    && chmod -R a+rX /opt/netops \
    && printf '%s\n' '#!/bin/sh' 'export PYTHONDONTWRITEBYTECODE=1' 'exec /opt/netops/venv/bin/netops "$@"' > /usr/local/bin/netops \
    && chmod 755 /usr/local/bin/netops
COPY deploy/compose/oxidized/config.yaml /etc/oxidized/config.yaml
COPY deploy/compose/oxidized/entrypoint.sh /usr/local/bin/oxidized-entrypoint
COPY deploy/compose/oxidized/archive-hook.sh /usr/local/bin/archive-hook
COPY deploy/compose/oxidized/targets.sh /usr/local/bin/targets
COPY deploy/compose/oxidized/cloudvision-read.sh /usr/local/bin/cloudvision-read
COPY deploy/compose/oxidized/input /etc/oxidized/input
COPY deploy/compose/oxidized/model /etc/oxidized/model
COPY deploy/compose/oxidized/sanitize.rb /usr/local/bin/oxidized-sanitize
# Same owner and mode as in the NetBox image: whichever container starts first creates the shared volume.
RUN install -d -m 2775 -g root /srv/inventory && chmod 755 /usr/local/bin/oxidized-entrypoint /usr/local/bin/archive-hook /usr/local/bin/oxidized-sanitize /usr/local/bin/targets /usr/local/bin/cloudvision-read \
    && chmod -R a+rX /etc/oxidized
# The filters come with Oxidized: another version may know fewer passwords.
COPY deploy/compose/oxidized/sanitize_check.py /tmp/sanitize_check.py
RUN /opt/netops/venv/bin/python -B /tmp/sanitize_check.py && rm /tmp/sanitize_check.py
ENTRYPOINT ["/usr/bin/dumb-init", "--", "/usr/local/bin/oxidized-entrypoint"]
CMD []
