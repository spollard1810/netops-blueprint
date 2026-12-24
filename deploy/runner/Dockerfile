# Semaphore runner image: the one place jobs execute.
#   * semaphore runner binary from the official image (static Go binary, same version as the server);
#   * a Python venv built only from uv.lock: netops, ansible-core, ansible-pylibssh, hvac (OpenBao lookups);
#   * the Ansible collections pinned in automation/collections.yml.
# Debian base instead of the official Alpine runner so the locked glibc wheels install unchanged.
# Build from the repository root (Dockerfile.dockerignore limits the context):
#   docker build -f deploy/runner/Dockerfile -t netops/runner:dev .
# Rebuild after changing uv.lock or automation/collections.yml; bump the semaphore tag together with
# services/semaphore.yaml (Renovate groups them).
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM semaphoreui/runner:v2.20.26@sha256:a2e182c87ebc888abb8eab165d95fab9bc243781ac0ae9a265036833afb8c7a7 AS semaphore

FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      ca-certificates git openssh-client tini procps \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1001 --gid 0 --home-dir /home/semaphore --create-home semaphore \
 && install -d -o 1001 -g 0 -m 0770 /var/lib/semaphore /tmp/semaphore /etc/semaphore \
 # Same owner and mode as in the NetBox image: whichever container starts first creates the shared volume.
 && install -d -m 2775 -g root /srv/inventory
COPY --from=semaphore /usr/local/bin/semaphore /usr/local/bin/semaphore
COPY --from=semaphore /usr/local/bin/runner-wrapper /usr/local/bin/runner-wrapper
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock .python-version /tmp/src/
COPY packages/inventory /tmp/src/packages/inventory
COPY connectors /tmp/src/connectors
COPY apps/automation /tmp/src/apps/automation
ENV UV_PYTHON_INSTALL_DIR=/opt/netops/python UV_PROJECT_ENVIRONMENT=/opt/netops/venv \
    UV_NO_CACHE=1 UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy
RUN --mount=type=secret,id=company-ca,target=/etc/ssl/certs/ca-certificates.crt \
    cd /tmp/src \
 && SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt uv sync --locked --no-dev --no-editable --package netops-blueprint --extra runner \
 && rm -rf /tmp/src /usr/local/bin/uv \
 && chmod -R a+rX /opt/netops
# Refuses launch answers that Ansible would run as code; first in PATH, so Semaphore starts this one.
COPY --chmod=0755 deploy/runner/ansible-playbook /opt/netops/bin/ansible-playbook
ENV PATH=/opt/netops/bin:/opt/netops/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 \
    ANSIBLE_COLLECTIONS_PATH=/usr/share/ansible/collections ANSIBLE_HOST_KEY_CHECKING=True
COPY automation/collections.yml /tmp/collections.yml
RUN --mount=type=secret,id=company-ca,target=/etc/ssl/certs/ca-certificates.crt \
    export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt; n=0 \
 # Galaxy sometimes answers with an error page for a minute.
 && until ansible-galaxy collection install --force -r /tmp/collections.yml -p /usr/share/ansible/collections; do \
      n=$((n + 1)); [ "$n" -lt 5 ] || exit 1; sleep $((n * 15)); done \
 && rm /tmp/collections.yml \
 && chmod -R a+rX /usr/share/ansible/collections
USER 1001
WORKDIR /home/semaphore
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/runner-wrapper"]
