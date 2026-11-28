# syntax=docker/dockerfile:1
# One image for both the API and the Celery worker (different commands in compose.yaml).

# ---------- deps: resolve and install dependencies into /app/.venv ----------
FROM python:3.13-slim AS deps
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Dependencies first: this layer is reused until pyproject.toml / uv.lock change.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# ---------- models: the embedding model, baked in so deploys never download it ----------
# Built from `deps`, not `builder`, so a code change does not download it again. Keep the
# default in step with Settings.embedding_model.
FROM deps AS models
ARG EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
RUN HF_HUB_DISABLE_TELEMETRY=1 /app/.venv/bin/python -c \
    "import sys; from fastembed import TextEmbedding; TextEmbedding(sys.argv[1], cache_dir='/opt/models')" \
    "$EMBEDDING_MODEL"

# ---------- build: install the project itself ----------
FROM deps AS builder
COPY officemates ./officemates
# --reinstall-package: uv's cache only notices pyproject.toml changes, so without this an
# image built after a source-only change would silently contain the previous code.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --reinstall-package officemates

# ---------- runtime: no build tools, no uv, non-root ----------
FROM python:3.13-slim AS runtime

RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /app --no-create-home app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --from=models --chown=app:app /opt/models /opt/models
# The model is in the image: never reach out to HuggingFace at runtime.
ENV OM_EMBEDDING_CACHE_DIR=/opt/models \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1

ARG GIT_SHA=dev
ENV OM_GIT_SHA=$GIT_SHA

USER app
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"]

CMD ["uvicorn", "officemates.main:app", "--host", "0.0.0.0", "--port", "8000"]
