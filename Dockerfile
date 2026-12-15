FROM ghcr.io/astral-sh/uv:0.10.12 AS uv
FROM python:3.12-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_NO_CACHE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra tracker --no-install-project
COPY netops netops
RUN uv sync --frozen --no-dev --extra tracker --no-editable
USER 65532:65532
ENTRYPOINT ["/app/.venv/bin/uvicorn", "netops.tracker:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
