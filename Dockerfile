# The stage 4 service image (S4-11): the API (default command), the job worker and the compose
# `init` one-shot all run from it. `docker compose up` builds it; see compose.yaml.
FROM python:3.11-slim

# uv, the same version as the lock file was made with (like a pinned SPM toolchain)
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app
RUN useradd --create-home --uid 1000 app

# Dependencies first, in a layer of their own: a code change does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

# The project itself, installed editable on purpose: factory_docs.config.ROOT is two folders
# above the package, so it must stay /app/src/factory_docs for ROOT to be /app.
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev \
    && python -c "from factory_docs.config import ROOT; assert str(ROOT) == '/app', ROOT"

# What the service, the worker and `init` read: config, prompts, scripts, the committed chunks
# and index build record, the manifest, and the stage 1 runs the SDS registry is built from.
# .dockerignore keeps out secrets, the raw corpus and everything else (S4-11).
COPY config.toml logging.json ./
COPY prompts ./prompts
COPY scripts ./scripts
COPY data ./data
COPY results/runs ./results/runs

# Mount points of the compose volumes, owned by `app`, so a new named volume starts writable.
RUN mkdir -p data/index/qdrant data/registry results/service results/alerts .cache/fastembed \
    && chown -R app:app data/index data/registry results .cache

USER app
EXPOSE 8000
CMD ["uvicorn", "factory_docs.service.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--log-config", "logging.json"]
