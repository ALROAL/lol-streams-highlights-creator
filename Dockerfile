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
# ffmpeg grabs frames, cuts and renders video; tesseract reads the in-game clock.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

# Dependencies first, so code changes don't reinstall them.
FROM base AS runtime
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY config ./config
COPY assets ./assets
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev
CMD ["highlights", "--help"]

# Adds ruff. docker compose uses this one and mounts src/ for live edits.
FROM runtime AS dev
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked
