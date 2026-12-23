# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:0.6 AS uv_bin
FROM denoland/deno:bin AS deno_bin

FROM python:3.12-slim AS builder

COPY --from=uv_bin /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Install dependencies first for optimal layer caching
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy source and install the package itself
COPY bot ./bot
RUN uv sync --frozen --no-dev

FROM python:3.12-slim AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# JS runtime required by yt-dlp-ejs for YouTube signature/challenge solving
COPY --from=deno_bin /deno /usr/local/bin/deno

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin appuser

WORKDIR /app
COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv
COPY --from=builder --chown=appuser:appuser /app/bot /app/bot

RUN mkdir -p /app/data /app/tmp && chown -R appuser:appuser /app/data /app/tmp

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/app/data/sporiler.db \
    TEMP_DIR=/app/tmp

USER appuser

EXPOSE 8080

VOLUME ["/app/data"]

CMD ["python", "-m", "bot.main"]
