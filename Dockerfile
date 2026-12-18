# syntax=docker/dockerfile:1
#
# Two-stage build: the toolchain stays in the builder, the runtime image carries
# only the application and its dependencies.
#
# Deliberate deviations from PLAN.md section 7 (recorded in NOTES.md F6):
#   * Python 3.14 instead of 3.12, matching the current stable release.
#   * Dependencies live in a venv owned by the runtime user, not in system
#     Python. `pip install .` into system Python as a non-root user fails, and
#     the venv is what lets `read_only: true` work without a writable layer.

FROM python:3.14-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

# The source must be present before `pip install .` — the build backend has to
# find the package (PLAN.md section 7).
COPY pyproject.toml README.md ./
COPY app ./app

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir . \
    && find /opt/venv -name '__pycache__' -type d -prune -exec rm -rf {} +


FROM python:3.14-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

# A non-root user with a fixed uid, matching the compose `user`.
RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin mcp

COPY --from=builder /opt/venv /opt/venv
COPY --chown=10001:10001 app /app/app

WORKDIR /app
USER 10001

EXPOSE 8000

# One worker on purpose: MCP sessions and the session→consumer table are
# in-process (NOTES.md F4).
CMD ["uvicorn", "app.entrypoint:factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
