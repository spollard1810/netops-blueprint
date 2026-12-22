# Gitea Actions runner for this repository's workflows (.gitea/workflows), host mode: each job runs as a process
# in this container. The image has git, uv and the gitea-runner binary, nothing else; a job installs the locked
# environment itself (`uv sync --locked`, cached in the `ci` volume). No docker socket, no device network, no job
# credentials, no JavaScript actions (nothing is fetched from public GitHub). The only secret a workflow sees is
# the observed-state read token (Actions secret OBSERVED_READ_TOKEN).
# Build from the repository root: docker build -f deploy/ci/Dockerfile -t netops/ci:dev .
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM docker.gitea.com/runner:6.2.1@sha256:cb9bf40fc1909f1443920a6970ebfa084a1285f2df0cbef884018a373ef0bbf0 AS runner

FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ca-certificates git procps tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1000 --home-dir /data --create-home ci
COPY --from=runner /usr/local/bin/gitea-runner /usr/local/bin/gitea-runner
COPY --from=runner /usr/local/bin/run.sh /usr/local/bin/run.sh
COPY --from=uv /uv /usr/local/bin/uv
USER 1000
WORKDIR /data
# run.sh registers once (state file in /data), then starts the daemon.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/run.sh"]
