FROM python:3.11-slim

WORKDIR /app

# Model cache inside /app so a non-root runtime user (Hugging Face Spaces runs as uid 1000) can read it.
ENV HF_HOME=/app/.cache/huggingface

# System deps for sentence-transformers + chromadb
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    git \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies (cached layer)
COPY requirements.txt .
# CPU-only torch first: the default wheel pulls ~3 GB of CUDA libraries the server can't use.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
    && pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY app/ ./app/

# Pre-download embedding model into the image so cold starts are fast.
# If the download fails (e.g. no internet at build time) the image still
# builds — the model will be fetched on first request instead.
RUN python -c "\
from sentence_transformers import SentenceTransformer; \
SentenceTransformer('BAAI/bge-small-en-v1.5')" || \
    echo "Model pre-download skipped — will fetch at runtime."

# Persistent data directories (Render mounts a disk here in paid tier;
# on free tier data survives restarts but resets on redeploy — fine for now)
RUN mkdir -p data/chroma data/uploads .cache/huggingface && chmod -R 777 /app/data /app/.cache

EXPOSE 8000

# $PORT is injected by Render at runtime
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
