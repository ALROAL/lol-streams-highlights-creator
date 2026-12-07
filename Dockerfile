# syntax=docker/dockerfile:1

FROM python:3.13-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/
ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    DATA_DIR=/data
WORKDIR /app
# Phase 2 adds ffmpeg and tesseract here.

# Dependencies first, so code changes don't reinstall them.
FROM base AS runtime
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY config ./config
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev
CMD ["highlights", "--help"]

# Adds pytest and ruff. docker compose uses this one and mounts src/ for live edits.
FROM runtime AS dev
COPY tests ./tests
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked
