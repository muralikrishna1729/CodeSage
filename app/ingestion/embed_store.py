import os
import time
import uuid
import threading
import inspect
import logging
from pathlib import Path
from functools import wraps

from fastembed import TextEmbedding, SparseTextEmbedding
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    VectorParams,
    SparseVectorParams,
    Modifier,
    SparseVector,
    PointStruct,
    Prefetch,
    FusionQuery,
    Fusion,
    Filter,
    FieldCondition,
    MatchValue,
)
from qdrant_client import models as qdrant_models

from app.ingestion.repo_map import build_repo_map
from app.config import Settings
from .chunker import TokenCounter, chunk_repo

# Expose chunk_repo for testability
chunk_repo = chunk_repo
from .clone import clean_repo, get_repo_revision, get_repo_name

settings = Settings()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cache directory — configurable via FASTEMBED_CACHE_PATH
# ---------------------------------------------------------------------------
CACHE_DIR = os.environ.get(
    "FASTEMBED_CACHE_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".model_cache"),
)

# ---------------------------------------------------------------------------
# Per-repository ingestion locks
# ---------------------------------------------------------------------------
_REPO_INGEST_LOCKS: dict[str, threading.Lock] = {}
_REPO_INGEST_LOCKS_GUARD = threading.Lock()

# ---------------------------------------------------------------------------
# Dense model (FastEmbed TextEmbedding, CPU ONNX)
# ---------------------------------------------------------------------------
_model: TextEmbedding | None = None
_model_lock = threading.Lock()


def get_model() -> TextEmbedding:
    """Return the singleton dense-embedding model, initializing it once."""
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:  # double-checked locking
                try:
                    _model = TextEmbedding(
                        model_name=settings.embed_model,
                        cache_dir=CACHE_DIR,
                        providers=["CPUExecutionProvider"],
                        lazy_load=True,
                        threads = 2
                    )
                    logger.info(
                        "[embed] FastEmbed TextEmbedding loaded: %s (CPU ONNX)",
                        settings.embed_model,
                    )
                except Exception as exc:
                    logger.error("[embed] Failed to initialize TextEmbedding: %s", exc)
                    raise
    return _model


# ---------------------------------------------------------------------------
# Sparse model (BM25)
# ---------------------------------------------------------------------------
_sparse_model: SparseTextEmbedding | None = None
_sparse_model_lock = threading.Lock()


def get_sparse_model() -> SparseTextEmbedding:
    """Return the singleton BM25 sparse model, initializing it once."""
    global _sparse_model
    if _sparse_model is None:
        with _sparse_model_lock:
            if _sparse_model is None:
                _sparse_model = SparseTextEmbedding(
                    model_name="Qdrant/bm25",
                    cache_dir=CACHE_DIR,
                )
    return _sparse_model


def get_token_counter() -> TokenCounter:
    """
    Return FastEmbed's public token-count callable for the configured model.

    The shared TextEmbedding instance owns the model-specific tokenizer, so
    counting neither scans unrelated caches nor runs a dummy embedding.
    """
    model = get_model()

    def count_tokens(text: str) -> int:
        return model.token_count(text) if text else 0

    return count_tokens


# ---------------------------------------------------------------------------
# Warmup
# ---------------------------------------------------------------------------

def warmup() -> float:
    """
    Load both embedding models and run one sample encode.

    Prevents the first real request from paying the full model-load cost,
    which would otherwise distort latency metrics.

    Returns:
        Seconds the warmup took (0.0 if already warm).
    """
    t0 = time.perf_counter()
    sample = ["warmup"]

    dense_vecs = list(get_model().embed(sample))
    assert len(dense_vecs) == 1, "Dense warmup produced unexpected output"

    list(get_sparse_model().embed(sample))

    return round(time.perf_counter() - t0, 3)


# ---------------------------------------------------------------------------
# Qdrant client
# ---------------------------------------------------------------------------

def _build_client() -> QdrantClient:
    """Build the Qdrant handle from settings.

    Works in dev (localhost:6333), inside the prod Compose network
    (QDRANT_HOST=qdrant), and against Qdrant Cloud (full https URL + API key).
    """
    if "://" in settings.qdrant_host:
        kwargs: dict = {"url": settings.qdrant_host}
    else:
        kwargs = {"host": settings.qdrant_host, "port": settings.qdrant_port}
        if settings.qdrant_https:
            kwargs["https"] = True
    if settings.qdrant_api_key:
        kwargs["api_key"] = settings.qdrant_api_key
    return QdrantClient(**kwargs)


client = _build_client()


# ---------------------------------------------------------------------------
# Pipeline progress helper
# ---------------------------------------------------------------------------

def _stage(progress, message: str) -> None:
    """/ingest/async passes a callback here so the UI can show live progress."""
    print(f"[ingest] {message}")
    if progress is not None:
        try:
            progress(message)
        except Exception as e:
            print(f"[ingest] progress callback failed (ignored): {e}")


# ---------------------------------------------------------------------------
# Collection management
# ---------------------------------------------------------------------------

def recreate_collection(name: str = settings.collection_name):
    """Create collection with Dense (768-dim, Cosine) + Sparse (BM25) vectors."""
    client.recreate_collection(
        collection_name=name,
        vectors_config={
            "dense": VectorParams(size=768, distance=Distance.COSINE),
        },
        sparse_vectors_config={
            "sparse": SparseVectorParams(modifier=Modifier.IDF),
        },
    )


def ensure_collection(name: str):
    """Create the collection if it doesn't exist; validate dimension if it does."""
    if not client.collection_exists(name):
        recreate_collection(name)
        return

    info = client.get_collection(name)
    vectors_config = info.config.params.vectors
    if isinstance(vectors_config, dict):
        dense_cfg = vectors_config.get("dense")
        size = getattr(dense_cfg, "size", None)
    else:
        size = getattr(vectors_config, "size", None)
    if size is not None and size != 768:
        raise ValueError(
            f"Collection '{name}' has dense dimension {size}; expected 768. "
            "The existing collection will not be recreated."
        )
    sparse_config = info.config.params.sparse_vectors
    sparse = sparse_config.get("sparse") if isinstance(sparse_config, dict) else None
    if sparse is None or sparse.modifier != Modifier.IDF:
        raise ValueError(
            f"Collection '{name}' must configure sparse BM25 with the IDF modifier. "
            "The existing collection will not be recreated."
        )


# ---------------------------------------------------------------------------
# Embedding helpers
# ---------------------------------------------------------------------------

def _embed_documents(texts: list[str]) -> list[list[float]]:
    """
    Embed a list of document texts using FastEmbed.

    Returns:
        List of float vectors, one per input text, preserving order.
    """
    if not texts:
        return []
    model = get_model()
    # FastEmbed.embed() returns a generator of numpy arrays
    vectors = list(model.embed(texts, batch_size=4))
    return [v.tolist() for v in vectors]


def _embed_query(query: str) -> list[float]:
    """
    Embed a single query string using FastEmbed.

    For jinaai/jina-embeddings-v2-base-code, FastEmbed uses the same
    embedding method for documents and queries (symmetric model; no
    separate query prefix required by the ONNX export).
    """
    model = get_model()
    vectors = list(model.embed([query]))
    return vectors[0].tolist()


# ---------------------------------------------------------------------------
# Generation manifest helpers
# ---------------------------------------------------------------------------

class PublicationUncertainError(RuntimeError):
    """Raised when manifest publication cannot be confirmed safely."""


def _stable_manifest_id(repo_name: str, collection: str) -> str:
    """Return a deterministic point ID for one repository/collection manifest."""
    identity = f"codesage:manifest:{collection}:{repo_name.strip().casefold()}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))


def _generate_staging_generation() -> str:
    """Create the immutable generation ID for one ingestion attempt."""
    return str(uuid.uuid4())


def _get_manifest_point(
    repo_name: str, collection: str = settings.collection_name
) -> dict | None:
    """Read the stable manifest, falling back to a legacy REPO_MAP point."""
    manifest_id = _stable_manifest_id(repo_name, collection)
    points = client.retrieve(
        collection_name=collection,
        ids=[manifest_id],
        with_payload=True,
        with_vectors=False,
    )
    if points:
        return dict(points[0].payload or {})

    # Repositories indexed before stable manifests used random REPO_MAP IDs.
    points, _ = client.scroll(
        collection_name=collection,
        scroll_filter=Filter(
            must=[
                FieldCondition(key="repo", match=MatchValue(value=repo_name)),
                FieldCondition(key="file_path", match=MatchValue(value="REPO_MAP")),
            ]
        ),
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    if not points:
        return None
    return dict(points[0].payload or {})


def get_manifest_point(
    repo_name: str, collection: str = settings.collection_name
) -> dict | None:
    """Public compatibility wrapper for reading a repository manifest."""
    return _get_manifest_point(repo_name, collection)


def get_manifest_generation(
    repo_name: str, collection: str = settings.collection_name
) -> str | None:
    """Return the currently published generation, including older manifest format."""
    manifest = _get_manifest_point(repo_name, collection)
    if not manifest:
        return None
    return manifest.get("active_generation") or manifest.get("generation")


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def store_chunks(
    chunks,
    repo_name: str,
    collection: str = settings.collection_name,
    progress=None,
    commit_sha: str | None = None,
    generation: str | None = None,
) -> int:
    """Embed and upsert chunks, tagging every staged point with its generation."""
    ensure_collection(collection)
    texts = [c.content if hasattr(c, "content") else c["content"] for c in chunks]

    _stage(progress, f"Generating dense embeddings for {len(texts)} chunks...")
    dense_embeddings = _embed_documents(texts)

    _stage(progress, f"Generating sparse BM25 vectors for {len(texts)} chunks...")
    sparse_embeddings = list(get_sparse_model().embed(texts, batch_size=4))

    if len(dense_embeddings) != len(chunks) or len(sparse_embeddings) != len(chunks):
        raise RuntimeError(
            "Embedding count mismatch: each chunk must have exactly one dense and sparse vector"
        )

    points = []
    for i, chunk in enumerate(chunks):
        s_vec = sparse_embeddings[i]
        file_path = chunk.file_path if hasattr(chunk, "file_path") else chunk["file_path"]
        func_name = chunk.function_name if hasattr(chunk, "function_name") else chunk["function_name"]
        start_line = chunk.start_line if hasattr(chunk, "start_line") else chunk["start_line"]
        end_line = chunk.end_line if hasattr(chunk, "end_line") else chunk["end_line"]
        content = chunk.content if hasattr(chunk, "content") else chunk["content"]
        parent_symbol = (
            getattr(chunk, "parent_symbol", None)
            if hasattr(chunk, "parent_symbol")
            else (chunk.get("parent_symbol") if isinstance(chunk, dict) else None)
        )

        payload = {
            "repo": repo_name,
            "file_path": file_path,
            "function_name": func_name,
            "start_line": start_line,
            "end_line": end_line,
            "content": content,
            "parent_symbol": parent_symbol,
            "commit_sha": commit_sha,
        }
        if generation is not None:
            payload["generation"] = generation

        points.append(
            PointStruct(
                id=str(uuid.uuid4()),
                vector={
                    "dense": dense_embeddings[i],
                    "sparse": SparseVector(
                        indices=s_vec.indices.tolist(),
                        values=s_vec.values.tolist(),
                    ),
                },
                payload=payload,
            )
        )

    # Keep batch boundaries: an exception may leave a partial staging generation,
    # but it cannot become visible until the manifest publishes that generation.
    batch_size = 64
    for idx in range(0, len(points), batch_size):
        client.upsert(collection_name=collection, points=points[idx : idx + batch_size])

    _stage(progress, f"Upserted {len(points)} points into '{collection}'.")
    return len(points)


def store_repo_map(
    repo_path: str,
    repo_name: str,
    collection: str = settings.collection_name,
    progress=None,
    commit_sha: str | None = None,
    generation: str | None = None,
):
    """Build and publish the repository manifest using its stable point ID."""
    _stage(progress, "Building REPO_MAP (directory tree + key files) ...")
    repo_map = build_repo_map(repo_path)
    summary_text = "DIRECTORY STRUCTURE:\n" + repo_map["directory_tree"] + "\n\n"
    for fname, content in repo_map["key_files"].items():
        summary_text += f"--- {fname} ---\n{content}\n\n"

    payload = {
        "repo": repo_name,
        "file_path": "REPO_MAP",
        "function_name": "STRUCTURE",
        "start_line": 0,
        "end_line": 0,
        "content": summary_text,
        "parent_symbol": None,
        "commit_sha": commit_sha,
    }
    if generation is not None:
        payload["generation"] = generation
        payload["active_generation"] = generation

    point = PointStruct(
        id=_stable_manifest_id(repo_name, collection),
        vector={"dense": _embed_query(summary_text)},
        payload=payload,
    )
    client.upsert(collection_name=collection, points=[point])
    _stage(progress, "Stored REPO MAP manifest.")


def get_repo_map_chunk(
    repo_name: str, collection: str = settings.collection_name
) -> dict | None:
    """Fetch the published repository-map content for use as retrieval context."""
    payload = _get_manifest_point(repo_name, collection)
    if not payload or not payload.get("content"):
        return None
    return {
        "score": 1.0,
        "file_path": "REPO_MAP",
        "function_name": "STRUCTURE",
        "start_line": 0,
        "end_line": 0,
        "content": payload["content"],
        "parent_symbol": None,
        "commit_sha": payload.get("commit_sha"),
    }


def delete_repo_points(
    repo_name: str, collection: str = settings.collection_name
):
    """Remove all stored points belonging to a repo so re-ingestion doesn't duplicate."""
    client.delete(
        collection_name=collection,
        points_selector=qdrant_models.FilterSelector(
            filter=qdrant_models.Filter(
                must=[
                    qdrant_models.FieldCondition(
                        key="repo", match=qdrant_models.MatchValue(value=repo_name)
                    )
                ]
            )
        ),
    )


def delete_points_by_generation(
    repo_name: str, generation: str, collection: str = settings.collection_name
) -> None:
    """Delete only chunk points for one exact repository generation."""
    if not generation:
        raise ValueError("A non-empty generation is required for generation-scoped cleanup")

    client.delete(
        collection_name=collection,
        points_selector=qdrant_models.FilterSelector(
            filter=qdrant_models.Filter(
                must=[
                    qdrant_models.FieldCondition(
                        key="repo", match=qdrant_models.MatchValue(value=repo_name)
                    ),
                    qdrant_models.FieldCondition(
                        key="generation", match=qdrant_models.MatchValue(value=generation)
                    ),
                ],
                must_not=[
                    qdrant_models.FieldCondition(
                        key="file_path", match=qdrant_models.MatchValue(value="REPO_MAP")
                    )
                ],
            )
        ),
    )


# ---------------------------------------------------------------------------
# Per-repository ingestion lock decorator
# ---------------------------------------------------------------------------

def _serialize_repo_ingestion(func):
    """Prevent simultaneous ingestion of the same repository."""
    signature = inspect.signature(func)

    @wraps(func)
    def wrapper(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        repo_value = str(bound.arguments["repo_url_or_path"]).strip()

        if "://" in repo_value:
            lock_key = f"github:{get_repo_name(repo_value)}"
        elif repo_value.startswith("git@"):
            lock_key = f"git:{repo_value.lower()}"
        else:
            lock_key = f"path:{str(Path(repo_value).resolve()).casefold()}"

        with _REPO_INGEST_LOCKS_GUARD:
            repo_lock = _REPO_INGEST_LOCKS.setdefault(lock_key, threading.Lock())

        with repo_lock:
            return func(*args, **kwargs)

    return wrapper


# ---------------------------------------------------------------------------
# Main ingestion entry point
# ---------------------------------------------------------------------------

@_serialize_repo_ingestion
def ingest_repo(
    repo_url_or_path: str,
    collection: str = settings.collection_name,
    force: bool = False,
    repo_name: str | None = None,
    progress=None,
) -> int:
    """Stage a complete repository generation, publish it, then retire the old one."""
    _stage(progress, f"Preparing collection '{collection}' ...")
    ensure_collection(collection)

    if "://" in repo_url_or_path or repo_url_or_path.startswith("git@"):
        _stage(progress, f"Cloning {repo_url_or_path} ...")
        canonical_name = get_repo_name(repo_url_or_path)
        if repo_name and repo_name.strip().lower() != canonical_name:
            raise ValueError(
                f"Repository name mismatch: expected {canonical_name}, got {repo_name}"
            )
        path = clean_repo(repo_url_or_path, force=force)
        name = canonical_name
    else:
        path = Path(repo_url_or_path).resolve()
        name = repo_name or path.name

    commit_sha = get_repo_revision(path)
    if commit_sha and not force:
        indexed_repo_map = get_repo_map_chunk(name, collection)
        if indexed_repo_map and indexed_repo_map.get("commit_sha") == commit_sha:
            _stage(
                progress,
                f"Repository '{name}' is already indexed at commit {commit_sha[:12]}. Skipping ingestion.",
            )
            return 0

    _stage(progress, f"Chunking {path} ...")
    token_counter = get_token_counter()
    chunks = chunk_repo(str(path), token_counter=token_counter)
    _stage(progress, f"Extracted {len(chunks)} chunks.")
    if not chunks:
        _stage(progress, "No chunks found; existing indexed generation was left unchanged.")
        return 0

    # Capture the old publication before writing anything for the new generation.
    old_manifest = _get_manifest_point(name, collection)
    old_generation = None
    if old_manifest:
        old_generation = old_manifest.get("active_generation") or old_manifest.get("generation")

    # Generation IDs are created internally so every ingestion attempt is unique.
    staging_generation = _generate_staging_generation()
    if not isinstance(staging_generation, str) or not staging_generation.strip():
        raise ValueError("The staging generation must be a non-empty string")
    if old_generation and staging_generation == old_generation:
        # Never allow staging cleanup or publication to target the currently
        # active generation, even in the event of an injected UUID collision.
        raise ValueError(
            "The staging generation must differ from the currently active generation"
        )

    _stage(progress, f"Staging generation '{staging_generation}' for '{name}' ...")
    try:
        n = store_chunks(
            chunks,
            repo_name=name,
            collection=collection,
            progress=progress,
            commit_sha=commit_sha,
            generation=staging_generation,
        )
        if n <= 0:
            raise RuntimeError("Chunk storage returned no stored points; manifest was not published")
    except Exception:
        # The generation is not published yet. Cleaning only this staging ID
        # cannot affect the previously active generation.
        try:
            delete_points_by_generation(name, staging_generation, collection)
        except Exception:
            logger.exception("Failed to clean incomplete staging generation %s", staging_generation)
        raise

    _stage(progress, f"Stored {n} staged chunks for repo '{name}'. Publishing manifest ...")
    try:
        store_repo_map(
            str(path),
            repo_name=name,
            collection=collection,
            progress=progress,
            commit_sha=commit_sha,
            generation=staging_generation,
        )
    except Exception as publish_error:
        # A transport timeout can occur after Qdrant has applied the upsert.
        # Read back the manifest before deciding whether publication happened.
        try:
            published_manifest = _get_manifest_point(name, collection)
        except Exception as read_error:
            raise PublicationUncertainError(
                f"Could not reconcile manifest publication for {name}; both old and staging generations were preserved"
            ) from read_error
        published_generation = (
            published_manifest.get("active_generation") or published_manifest.get("generation")
            if published_manifest
            else None
        )
        if published_generation != staging_generation:
            raise PublicationUncertainError(
                f"Manifest publication for {name} is unconfirmed; both old and staging generations were preserved"
            ) from publish_error
        _stage(progress, "Manifest timeout reconciled: the new generation is active.")
    else:
        try:
            published_manifest = _get_manifest_point(name, collection)
        except Exception as read_error:
            raise PublicationUncertainError(
                f"Manifest write returned but read-back failed for {name}; previous generation was preserved"
            ) from read_error
        published_generation = (
            published_manifest.get("active_generation") or published_manifest.get("generation")
            if published_manifest
            else None
        )
        if published_generation != staging_generation:
            raise PublicationUncertainError(
                f"Manifest read-back did not confirm generation {staging_generation}; previous generation was preserved"
            )

    # Publication is now confirmed. Only now can the old chunk generation retire.
    if old_generation and old_generation != staging_generation:
        delete_points_by_generation(name, old_generation, collection)
        _stage(progress, f"Retired previous generation '{old_generation}'.")

    _stage(progress, f"Repository '{name}' is published at generation '{staging_generation}'.")
    return n


# ---------------------------------------------------------------------------
# Search (Dense + Sparse RRF)
# ---------------------------------------------------------------------------

def search(
    query: str,
    repo_name: str,
    top_k: int = 5,
    collection: str = settings.collection_name,
    generation: str | None = None,
):
    """Hybrid search scoped to the active generation, or legacy-only data."""
    dense_vec = _embed_query(query)
    sparse_obj = list(get_sparse_model().query_embed(query))[0]
    sparse_vec = SparseVector(
        indices=sparse_obj.indices.tolist(),
        values=sparse_obj.values.tolist(),
    )

    active_generation = generation
    manifest = None
    if active_generation is None:
        manifest = _get_manifest_point(repo_name, collection)
        if manifest:
            active_generation = manifest.get("active_generation") or manifest.get("generation")

    must_conditions = [FieldCondition(key="repo", match=MatchValue(value=repo_name))]
    if active_generation:
        must_conditions.append(
            FieldCondition(key="generation", match=MatchValue(value=active_generation))
        )
    else:
        # No manifest means this repository may have pre-generation legacy points.
        # Exclude every staged generation so first-ingest partial writes stay invisible.
        must_conditions.append(qdrant_models.IsEmptyCondition(
            is_empty=qdrant_models.PayloadField(key="generation")
        ))

    repo_filter = Filter(
        must=must_conditions,
        must_not=[FieldCondition(key="file_path", match=MatchValue(value="REPO_MAP"))],
    )

    response = client.query_points(
        collection_name=collection,
        prefetch=[
            Prefetch(query=dense_vec, using="dense", filter=repo_filter, limit=top_k * 2),
            Prefetch(query=sparse_vec, using="sparse", filter=repo_filter, limit=top_k * 2),
        ],
        query=FusionQuery(fusion=Fusion.RRF),
        limit=top_k,
    )

    return [
        {
            "score": r.score,
            "file_path": r.payload["file_path"],
            "function_name": r.payload["function_name"],
            "start_line": r.payload["start_line"],
            "end_line": r.payload["end_line"],
            "content": r.payload["content"],
            "parent_symbol": r.payload.get("parent_symbol"),
            "commit_sha": r.payload.get("commit_sha"),
        }
        for r in response.points
    ]


# ---------------------------------------------------------------------------
# Repo listing
# ---------------------------------------------------------------------------

def list_ingested_repos(
    collection: str = settings.collection_name,
) -> list[dict]:
    """Distinct repos currently indexed in `collection`, with point counts."""
    ensure_collection(collection)
    counts: dict[str, int] = {}
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=collection,
            limit=1000,
            offset=offset,
            with_payload=["repo"],
            with_vectors=False,
        )
        for p in points:
            repo = (p.payload or {}).get("repo")
            if repo:
                counts[repo] = counts.get(repo, 0) + 1
        if offset is None:
            break
    return [{"repo_name": r, "points": n} for r, n in sorted(counts.items())]


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Ingest a repo (GitHub URL or local path) into Qdrant."
    )
    parser.add_argument(
        "repo",
        help="GitHub URL (e.g. https://github.com/user/repo) or local repo path.",
    )
    parser.add_argument("--collection", default=settings.collection_name, help="Qdrant collection name.")
    parser.add_argument("--name", default=None, help="Override repo name stored in point payloads.")
    parser.add_argument("--force", action="store_true", help="Force a fresh re-clone for URLs.")
    args = parser.parse_args()

    ingest_repo(args.repo, collection=args.collection, force=args.force, repo_name=args.name)


# ---------------------------------------------------------------------------
# End of file
# ---------------------------------------------------------------------------
