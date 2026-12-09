# syntax=docker/dockerfile:1
FROM python:3.12-slim AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt .
RUN python -m venv /venv && /venv/bin/pip install -r requirements.txt

FROM python:3.12-slim
# MALLOC_ARENA_MAX keeps glibc from reserving a memory arena per thread (lower RSS).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/venv/bin:$PATH" \
    MALLOC_ARENA_MAX=2
# DejaVu: a bold font with Cyrillic for meme captions (the slim image has no fonts at all).
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
COPY --from=build /venv /venv
WORKDIR /app
COPY app ./app
COPY miniapp ./miniapp
COPY scripts/export_legacy_db.py ./scripts/export_legacy_db.py
# Runs as root on purpose: Railway mounts volumes root-owned, and the database lives on /data.
EXPOSE 8080
CMD ["python", "-m", "app"]
