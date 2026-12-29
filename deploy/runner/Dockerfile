# Semaphore runner image: the one place jobs execute. Every start of a container is one job (start.sh).
# Compose starts it as root, without root's rights, and Semaphore starts each job as `semaphore` (services/runner.yaml).
#   * semaphore runner binary from the official image (static Go binary, same version as the server);
#   * a Python venv built only from uv.lock: netops, ansible-core, ansible-pylibssh, hvac (OpenBao lookups);
#   * the Ansible collections pinned in automation/collections.yml;
#   * /etc/netops/code, the digests of the code in here: a job compares them with what was merged (code_digest.py).
# Debian base instead of the official Alpine runner so the locked glibc wheels install unchanged.
# Build from the repository root (Dockerfile.dockerignore limits the context):
#   docker build -f deploy/runner/Dockerfile -t netops/runner:dev .
# Rebuild after changing uv.lock, automation/collections.yml or automation/galaxy.url; bump the semaphore tag
# together with services/semaphore.yaml (renovate.json groups them).
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM semaphoreui/runner-community:v2.20.26@sha256:ee6989ddec02c8c50f6696cdbe79c996639e0b91eefdcdf335a5deac87e3be74 AS semaphore
FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      ca-certificates git openssh-client tini procps \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1001 --gid 0 --home-dir /home/semaphore --create-home semaphore \
 && install -d -o 1001 -g 0 -m 0770 /var/lib/semaphore && install -d -m 0700 /var/lib/runner \
 # Same owner and mode as in the NetBox image: whichever container starts first creates the shared volume.
 && install -d -m 2775 -g root /srv/inventory
COPY --from=semaphore /usr/local/bin/semaphore /usr/local/bin/semaphore
COPY --from=semaphore /usr/local/bin/runner-wrapper /usr/local/bin/runner-wrapper
# start.sh waits for these two messages. A version that words them differently must stop here, not in operation.
RUN grep -q 'Task enqueued' /usr/local/bin/semaphore && grep -q 'Task removed from running list' /usr/local/bin/semaphore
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
ENV PATH=/opt/netops/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 \
    ANSIBLE_COLLECTIONS_PATH=/usr/share/ansible/collections ANSIBLE_HOST_KEY_CHECKING=True
COPY automation/collections.yml automation/galaxy.sh automation/galaxy.url /tmp/automation/
RUN --mount=type=secret,id=company-ca,target=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt sh /tmp/automation/galaxy.sh install /usr/share/ansible/collections \
 && rm -r /tmp/automation \
 && chmod -R a+rX /usr/share/ansible/collections
COPY --chmod=0755 deploy/runner/start.sh /usr/local/bin/start.sh
COPY --chmod=0755 deploy/runner/code_digest.py /usr/local/bin/code-digest
RUN --mount=type=bind,target=/src install -d /etc/netops && code-digest /src > /etc/netops/code
USER 1001
WORKDIR /home/semaphore
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/start.sh"]
