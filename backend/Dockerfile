FROM python:3.12-slim AS backend-base

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    git \
    libpq-dev \
    curl \
    cargo \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/usr/local/cargo/bin:${PATH}"

RUN groupadd -r appuser && useradd -r -g appuser -d /app -s /sbin/nologin appuser

# The lock (scripts/lock-requirements.sh) carries the PyTorch CPU index as an
# --extra-index-url line, so torch resolves to the +cpu wheel (no CUDA).
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

# langfuse is optional (tracing, LANGFUSE_ENABLED) and NOT in the hash-locked
# requirements (its httpx pin conflicts with fastmcp), so it is opt-in at build
# time: --build-arg INSTALL_LANGFUSE=true. The default image installs only
# hash-verified packages. A failed opt-in install fails the build.
ARG INSTALL_LANGFUSE=false
RUN if [ "$INSTALL_LANGFUSE" = "true" ]; then pip install --no-cache-dir langfuse==3.0.0; fi

COPY backend/app ./app

# Preload the embedding model at build time, pinned to a hub commit sha
# (BAAI/bge-base-en-v1.5). The same EMBED_MODEL_REVISION is exported to the
# runtime env and read by app/rag/retrieval/weaviate_semantic.py, so the app
# loads exactly the baked revision. Bump both the default here and
# _EMBED_MODEL_DEFAULT_REVISION there, then re-index.
ARG EMBED_MODEL_REVISION=a5beb1e3e68b9ab74eb54cfd186867f64f240e1a
ENV EMBED_MODEL_REVISION=${EMBED_MODEL_REVISION}
RUN python -c "import os; from sentence_transformers import SentenceTransformer; _ = SentenceTransformer('BAAI/bge-base-en-v1.5', revision=os.environ['EMBED_MODEL_REVISION'])"

# Cache dir for HuggingFace models
RUN mkdir -p /app/.cache/huggingface && cp -r /root/.cache/huggingface/* /app/.cache/huggingface/ && cp -r /root/.cache/torch /app/.cache/torch 2>/dev/null || true

ENV HF_HOME=/app/.cache/huggingface

RUN chown -R appuser:appuser /app

USER appuser

# tree-sitter-language-pack fetches grammars on first use — prefetch them at
# build time (into appuser's cache) so indexing never downloads at runtime.
# Skipped until requirements.txt is re-locked with the package.
RUN python -c "import importlib.util as u, sys; sys.exit(0) if not u.find_spec('tree_sitter_language_pack') else __import__('tree_sitter_language_pack').download(['python', 'java', 'typescript', 'tsx', 'javascript'])"

EXPOSE 8000 8002

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--limit-concurrency", "100", "--timeout-keep-alive", "30"]
