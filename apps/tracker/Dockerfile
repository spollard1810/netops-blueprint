FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml .python-version uv.lock ./
COPY apps/automation/pyproject.toml apps/automation/
COPY apps/tracker/pyproject.toml apps/tracker/
COPY packages/inventory/pyproject.toml packages/inventory/
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package netops-tracker --no-install-workspace
COPY packages/inventory/netops_inventory packages/inventory/netops_inventory
COPY apps/tracker/netops_tracker apps/tracker/netops_tracker
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package netops-tracker --no-editable

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
WORKDIR /app
COPY --from=build /app/.venv .venv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65532:65532
ENTRYPOINT ["/app/.venv/bin/uvicorn", "netops_tracker.tracker:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
