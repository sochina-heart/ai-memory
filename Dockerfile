# syntax=docker/dockerfile:1

FROM node:22-alpine AS web-builder

WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.14-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app
COPY scripts/container-entrypoint.py ./scripts/container-entrypoint.py
COPY --from=web-builder /web/dist ./web/dist

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin aimemory \
    && mkdir -p /app/data /app/logs \
    && chown -R aimemory:aimemory /app

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONPATH=/app \
    AI_MEMORY_HOST=0.0.0.0 \
    AI_MEMORY_PORT=8765 \
    AI_MEMORY_LOG_DIR=/app/logs \
    AI_MEMORY_SECRET_POLICY=regex \
    AI_MEMORY_SECRETS_OVERLAY=1 \
    AI_MEMORY_WEB_DIST=/app/web/dist

VOLUME ["/app/data", "/app/logs"]
EXPOSE 8765

USER aimemory
ENTRYPOINT ["python", "scripts/container-entrypoint.py"]
