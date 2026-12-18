# syntax=docker/dockerfile:1
#
# The toolchain stays in the builder; the runtime image carries
# only the application and its dependencies.
#
FROM ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 AS uv
FROM python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS base
FROM base AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /build

COPY --from=uv /uv /bin/uv
COPY pyproject.toml uv.lock README.md LICENCE ./
RUN UV_PROJECT_ENVIRONMENT=/opt/build uv sync --locked --only-group build --no-build \
    && UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --locked --no-default-groups --no-install-project --no-build

COPY app ./app

ARG VERSION
ARG SOURCE_REVISION
RUN printf '%s\n' "$SOURCE_REVISION" | grep -Eq '^([0-9a-f]{40}|[0-9a-f]{64})$' \
    || { echo "Set SOURCE_REVISION to the full Git commit SHA" >&2; exit 1; }
RUN uv build --wheel --no-build-isolation --python /opt/build/bin/python \
    && uv pip install --python /opt/venv/bin/python --no-deps dist/*.whl \
    && /opt/venv/bin/python -I -c "import app.entrypoint, app.setup, app.check" \
    && test "$VERSION" = "$(/opt/venv/bin/python -I -c 'import app; print(app.__version__)')" \
    && find /opt/venv -name '__pycache__' -type d -prune -exec rm -rf {} +

FROM base AS runtime

ARG VERSION
ARG SOURCE_REVISION
LABEL org.opencontainers.image.title="Scoped MCP for Plane" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

# A non-root user with a fixed uid.
RUN groupadd --gid 10001 mcp \
    && useradd --no-create-home --no-log-init --uid 10001 --gid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin mcp

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
USER 10001:10001

# Exercise the installed package as the service user before tagging the image.
RUN python -I -c "import app.entrypoint, app.setup, app.check"

EXPOSE 8000

# Keep one worker so session follow-up requests reach the same SDK session manager.
CMD ["uvicorn", "app.entrypoint:factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
