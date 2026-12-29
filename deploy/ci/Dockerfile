# Gitea Actions runner for this repository's workflows (.gitea/workflows), host mode: each job runs as a process
# in this container, and every start of the container is one job (start.sh, deploy/compose/services/ci.yaml).
# The image has the tools of the tests, uv, the gitea-runner binary, and what a check installs: both Pythons, the packages
# of uv.lock and the collections. A pull request that changes one of these lists downloads the difference. No docker
# socket, no JavaScript actions, no secrets. What a job can reach: deploy/compose/services/ci.yaml.
# Build from the repository root (Dockerfile.dockerignore limits the context):
#   docker build -f deploy/ci/Dockerfile -t netops/ci:dev .
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM docker.gitea.com/runner:6.2.1@sha256:cb9bf40fc1909f1443920a6970ebfa084a1285f2df0cbef884018a373ef0bbf0 AS runner

FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      ca-certificates curl git openssl tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1000 --home-dir /data --create-home ci
COPY --from=runner /usr/local/bin/gitea-runner /usr/local/bin/gitea-runner
COPY --from=runner --chmod=0755 /usr/local/bin/run.sh /usr/local/bin/run.sh
COPY --from=uv /uv /usr/local/bin/uv
COPY --chmod=0755 deploy/ci/start.sh /usr/local/bin/start.sh
# The lists only, no code: a new version with the same lists keeps the next layer.
COPY . /tmp/src
# 3.14 is the Python of the NetBox image (automation/validate.sh runs the shared code with both).
RUN --mount=type=secret,id=company-ca,target=/etc/ssl/certs/ca-certificates.crt \
    cd /tmp/src \
 && export HOME=/tmp/src SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
      UV_CACHE_DIR=/opt/netops/cache UV_PYTHON_INSTALL_DIR=/opt/netops/python UV_PYTHON_BIN_DIR=/usr/local/bin \
 && uv python install "$(cat .python-version)" 3.14 \
 && uv sync --locked --all-packages --all-extras --python 3.14 \
 && uv sync --locked --all-packages --all-extras \
 && PATH="$PWD/.venv/bin:$PATH" sh automation/galaxy.sh install /usr/share/ansible/collections \
 && cp automation/collections.yml /usr/share/ansible/collections/ \
 && rm -rf /tmp/src \
 && chmod -R a+rX /opt/netops /usr/share/ansible/collections
# automation/validate.sh compares it: the runner of another version may lack what this version's tests need.
COPY deploy/ci/Dockerfile /opt/netops/Dockerfile
ENV HOME=/data
# No USER: what has the registration token in its environment stays root, `docker exec` included. start.sh becomes `ci`.
# tini clears away what a job leaves of ended processes, and passes the signal to stop on to all of its own (-g).
ENTRYPOINT ["tini", "-g", "--", "start.sh"]
