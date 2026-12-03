# Python 3.13 is required: tree-sitter==0.25.0 has no prebuilt wheel for 3.14,
# and the 0.26.x fallback native-crashes with the 0.25.x grammar packages
# during AST chunking (see README version note).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FASTEMBED_CACHE_PATH=/app/.cache/fastembed

# git is required by GitPython when /ingest clones repos
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install dependencies before copying source for better layer caching.
# fastembed==0.9.1 pulls in CPU onnxruntime automatically — no CUDA packages.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/

# ---------------------------------------------------------------------------
# Bake the FastEmbed ONNX model into the image.
# This runs CPU inference to verify the model is functional before shipping.
# The cache directory matches FASTEMBED_CACHE_PATH so the app finds it at
# runtime without re-downloading.
# ---------------------------------------------------------------------------
RUN python -c "\
import os, numpy as np; \
from fastembed import TextEmbedding; \
cache = os.environ.get('FASTEMBED_CACHE_PATH', '/app/.cache/fastembed'); \
print(f'[docker-build] Preloading FastEmbed model to {cache}...', flush=True); \
model = TextEmbedding(model_name='jinaai/jina-embeddings-v2-base-code', cache_dir=cache, providers=['CPUExecutionProvider']); \
texts = ['How does Python list comprehension work?', 'def add(a, b):\n    return a + b']; \
embs = list(model.embed(texts)); \
assert len(embs) == 2, f'Expected 2 embeddings, got {len(embs)}'; \
assert embs[0].shape == (768,), f'Expected dim 768, got {embs[0].shape}'; \
assert embs[1].shape == (768,), f'Expected dim 768, got {embs[1].shape}'; \
assert np.all(np.isfinite(embs[0])) and np.all(np.isfinite(embs[1])), 'Non-finite values'; \
v0 = embs[0].tolist(); \
assert isinstance(v0, list) and len(v0) == 768; \
print(f'[docker-build] FastEmbed model verified: dim={embs[0].shape[0]}, CPU ONNX', flush=True); \
"

EXPOSE 8010 8501

# Default target is the backend; docker-compose.prod.yml overrides the command
# for the frontend container.
CMD ["uvicorn", "app.api.routes:app", "--host", "0.0.0.0", "--port", "8010"]
