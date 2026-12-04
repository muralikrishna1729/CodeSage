from types import SimpleNamespace
from app.ingestion import embed_store

COMMIT_SHA = "a" * 40


def setup_models(monkeypatch):
    monkeypatch.setattr(
        embed_store,
        "_embed_documents",
        lambda texts: [[0.1] * 768 for _ in texts],
    )
    monkeypatch.setattr(embed_store, "_embed_query", lambda text: [0.1] * 768)
    monkeypatch.setattr(
        embed_store,
        "sparse_vector",
        lambda text: ([1, 2], [0.5, 0.5]),
    )
    monkeypatch.setattr(embed_store, "ensure_collection", lambda *a, **k: None)
    monkeypatch.setattr(embed_store,"_get_manifest_point",lambda *args, **kwargs: None)

def test_store_chunks_saves_commit_sha(monkeypatch):
    setup_models(monkeypatch)
    captured = {}
    monkeypatch.setattr(
        embed_store.client,
        "upsert",
        lambda **kwargs: captured.update(kwargs),
    )
    chunk = {
        "file_path": "main.py",
        "function_name": "hello",
        "start_line": 1,
        "end_line": 2,
        "content": "def hello(): pass",
        "parent_symbol": None,
    }
    embed_store.store_chunks(
        [chunk],
        repo_name="owner/repo",
        commit_sha=COMMIT_SHA,
    )
    payload = captured["points"][0].payload
    assert payload["commit_sha"] == COMMIT_SHA
    assert payload["repo"] == "owner/repo"


def test_store_repo_map_saves_commit_sha(monkeypatch):
    setup_models(monkeypatch)
    monkeypatch.setattr(
        embed_store,
        "build_repo_map",
        lambda path: {
            "directory_tree": "src/",
            "key_files": {"main.py": "print('hello')"},
        },
    )
    captured = {}
    monkeypatch.setattr(
        embed_store.client,
        "upsert",
        lambda **kwargs: captured.update(kwargs),
    )
    embed_store.store_repo_map(
        repo_path="fake/path",
        repo_name="owner/repo",
        commit_sha=COMMIT_SHA,
    )
    payload = captured["points"][0].payload
    assert payload["commit_sha"] == COMMIT_SHA
    assert payload["file_path"] == "REPO_MAP"


def test_search_returns_commit_sha(monkeypatch):
    setup_models(monkeypatch)
    monkeypatch.setattr(
        embed_store, "_get_manifest_point", lambda *args, **kwargs: None,
    )
    payload = {
        "repo": "owner/repo",
        "file_path": "main.py",
        "function_name": "hello",
        "start_line": 1,
        "end_line": 2,
        "content": "def hello(): pass",
        "parent_symbol": None,
        "commit_sha": COMMIT_SHA,
    }
    monkeypatch.setattr(
        embed_store.client,
        "query_points",
        lambda **kwargs: SimpleNamespace(
            points=[
                SimpleNamespace(score=0.95, payload=payload)
            ]
        ),
    )
    results = embed_store.search(
        query="hello",
        repo_name="owner/repo",
    )
    assert len(results) == 1
    assert results[0]["commit_sha"] == COMMIT_SHA


def test_get_repo_map_chunk_returns_commit_sha(monkeypatch):
    monkeypatch.setattr(
        embed_store, "_get_manifest_point",
        lambda *args, **kwargs: {"repo": "owner/repo", "file_path": "REPO_MAP", "content": "DIRECTORY STRUCTURE:\nsrc/", "commit_sha": COMMIT_SHA},
    )
    payload = {
        "repo": "owner/repo",
        "file_path": "REPO_MAP",
        "content": "DIRECTORY STRUCTURE:\nsrc/",
        "commit_sha": COMMIT_SHA,
    }
    monkeypatch.setattr(
        embed_store.client,
        "scroll",
        lambda **kwargs: ([SimpleNamespace(payload=payload)], None),
    )
    result = embed_store.get_repo_map_chunk(repo_name="owner/repo")
    assert result is not None
    assert result["commit_sha"] == COMMIT_SHA
    assert result["file_path"] == "REPO_MAP"


def test_store_repo_map_bounds_embedding_but_preserves_full_manifest(monkeypatch):
    setup_models(monkeypatch)
    long_tree = "src/" + ("\n  module.py" * 1000)
    captured_embedding_text = []
    captured_upsert = {}

    monkeypatch.setattr(
        embed_store,
        "build_repo_map",
        lambda path: {"directory_tree": long_tree, "key_files": {"README.md": "end-of-map"}},
    )
    monkeypatch.setattr(
        embed_store,
        "_embed_documents",
        lambda texts: (
            captured_embedding_text.extend(texts) or [[0.1] * 768 for _ in texts]
        ),
    )
    monkeypatch.setattr(
        embed_store.client,
        "upsert",
        lambda **kwargs: captured_upsert.update(kwargs),
    )

    embed_store.store_repo_map(
        repo_path="fake/path",
        repo_name="owner/large-repo",
        commit_sha=COMMIT_SHA,
    )

    payload = captured_upsert["points"][0].payload
    assert len(captured_embedding_text) == 1
    assert len(captured_embedding_text[0]) <= 3000
    assert payload["content"].endswith("--- README.md ---\\nend-of-map\\n\\n")
    assert len(payload["content"]) > len(captured_embedding_text[0])
