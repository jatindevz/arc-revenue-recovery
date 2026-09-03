# ARC service image.
#
# Two-stage so the runtime layer carries no build toolchain, and non-root because
# a container that can trigger money movement should not also be able to rewrite
# its own filesystem.

FROM python:3.12-slim AS build

WORKDIR /build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1

COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --quiet --upgrade pip \
 && /opt/venv/bin/pip install --quiet .

FROM python:3.12-slim

LABEL org.opencontainers.image.title="ARC — Autonomous Recovery Controller"
LABEL org.opencontainers.image.description="Bounded, auditable failed-payment recovery"

# curl is here only so the container healthcheck can reach /healthz without
# shipping a second interpreter.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 arc

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY --chown=arc:arc src ./src
COPY --chown=arc:arc config ./config
COPY --chown=arc:arc pyproject.toml ./
RUN mkdir -p /app/data/runs /app/models /app/reports && chown -R arc:arc /app

USER arc
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    ARC_DB_PATH=/app/data/runs/arc.db

EXPOSE 8080

HEALTHCHECK --interval=20s --timeout=4s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1

# The service refuses to bind without ARC_ADMIN_TOKEN. That is deliberate: the
# admin surface can trigger recovery batches, so there is no unauthenticated
# default to fall back to.
CMD ["python", "-m", "arc.cli", "serve", "--host", "0.0.0.0", "--port", "8080"]
