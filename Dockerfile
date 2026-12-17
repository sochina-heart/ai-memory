# syntax=docker/dockerfile:1

FROM node:22-alpine AS web-builder

WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.14-slim AS native-builder

ENV RUSTUP_DIST_SERVER=https://mirrors.aliyun.com/rustup \
    RUSTUP_UPDATE_ROOT=https://mirrors.aliyun.com/rustup/rustup

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential ca-certificates curl pkg-config \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

WORKDIR /src
COPY native ./native

RUN uv venv /opt/maturin \
    && uv pip install --python /opt/maturin/bin/python 'maturin>=1.8,<2' \
    && mkdir -p /root/.cargo \
    && printf '%s\n' \
        '[source.crates-io]' \
        'replace-with = "aliyun"' \
        '[source.aliyun]' \
        'registry = "sparse+https://mirrors.aliyun.com/crates.io-index/"' \
        > /root/.cargo/config.toml \
    && curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs \
        | sh -s -- -y --profile minimal --default-toolchain stable \
    && . /root/.cargo/env \
    && export PATH="/opt/maturin/bin:${PATH}" \
    && maturin build --release -o /out --interpreter python3 --manifest-path native/ai_memory_retrieval/Cargo.toml \
    && maturin build --release -o /out --interpreter python3 --manifest-path native/ai_memory_document/Cargo.toml \
    && maturin build --release -o /out --interpreter python3 --manifest-path native/ai_memory_gm/Cargo.toml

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

COPY --from=native-builder /out /tmp/wheels
RUN uv pip install --python /app/.venv/bin/python /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels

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

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import socket; s = socket.create_connection(('127.0.0.1', 8765), 3); s.close()"]

USER aimemory
ENTRYPOINT ["python", "scripts/container-entrypoint.py"]
