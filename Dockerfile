# syntax=docker/dockerfile:1
#
# Two-stage build: the toolchain stays in the builder, the runtime image carries
# only the application and its dependencies.
#
FROM python:3.14-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

# The source must be present before `pip install .` — the build backend has to
# find the package.
COPY pyproject.toml README.md ./
COPY app ./app

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir . \
    && /opt/venv/bin/python -I -c "import app.entrypoint, app.setup, app.check" \
    && find /opt/venv -name '__pycache__' -type d -prune -exec rm -rf {} +


FROM python:3.14-slim AS runtime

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
RUN python -c "import app.entrypoint, app.setup, app.check"

EXPOSE 8000

# One worker on purpose: MCP sessions and the session→consumer table are
# in-process (NOTES.md F4).
CMD ["uvicorn", "app.entrypoint:factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
