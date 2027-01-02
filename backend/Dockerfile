# backend/Dockerfile

FROM python:3.11-slim

# uv installs exactly the versions pinned in uv.lock
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /uvx /bin/

WORKDIR /app

# System libraries needed for lxml (your scraper uses it)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libxml2-dev \
    libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

# Install Python packages first (this layer gets cached —
# rebuilds are fast unless pyproject.toml or uv.lock change).
# Into the image's system Python, so `uvicorn` stays on PATH; no dependency
# group (dev, eval): only what the app runs on.
ENV UV_PROJECT_ENVIRONMENT=/usr/local \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-default-groups

# The RAG embedding model (ADR 0050), checked against its SHA-256 and baked
# into the image: a container never downloads it. Its own layer, rebuilt
# only when embeddings.py changes.
ENV EMBEDDING_MODEL_DIR=/opt/embeddings/all-MiniLM-L6-v2
COPY app/services/embeddings.py /tmp/embeddings.py
RUN python /tmp/embeddings.py && rm /tmp/embeddings.py

# Now copy your actual code
COPY . .

EXPOSE 8000

# Apply migrations (as MIGRATION_DATABASE_URL, the tables' owner), let the
# app's role sign in, then start the API as that role (ADR 0012). A database
# created by the old create_all startup step is refused until stamped (see
# migrations/versions/0001_baseline.py). Then the RAG store (ADR 0050): the
# shared texts (as the owner) and any evaluation still without its entry
# (as the app). Either failing is logged and the API starts anyway: an
# evaluation then gets less context, never an error. On SIGTERM uvicorn stops taking
# connections and gives open requests 30 s; /readyz says 503 meanwhile
# (ADR 0050).
CMD ["sh", "-c", "alembic upgrade head && python -m scripts.app_db_login && { python -m scripts.audit_partitions || echo 'audit_partitions failed: see the log above'; } && { python -m scripts.direct_uploads || echo 'direct_uploads failed: see the log above'; } && { python -m scripts.seed_knowledge || echo 'seed_knowledge failed: see the log above'; } && { python -m scripts.backfill_evaluation_embeddings || echo 'backfill failed: see the log above'; } && exec uvicorn main_api:app --host 0.0.0.0 --port 8000 --loop asyncio --timeout-graceful-shutdown 30"]