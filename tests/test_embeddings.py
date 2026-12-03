from types import SimpleNamespace

import pytest

from app.ingestion import embeddings


def test_sparse_vectors_are_deterministic_and_count_terms():
    first = embeddings.sparse_vector("Gemini code search Gemini")
    second = embeddings.sparse_vector("Gemini code search Gemini")

    assert first == second
    indices, values = first
    assert indices == sorted(indices)
    assert len(indices) == len(values)
    assert len(indices) == 3
    assert max(values) == 2.0


def test_empty_document_batch_does_not_call_gemini(monkeypatch):
    monkeypatch.setattr(
        embeddings,
        "get_client",
        lambda: pytest.fail("Gemini should not be called for an empty batch"),
    )

    assert embeddings.embed_documents([]) == []


def test_gemini_document_embedding_uses_configured_dimension(monkeypatch):
    class FakeModels:
        def __init__(self):
            self.calls = []

        def embed_content(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                embeddings=[
                    SimpleNamespace(values=[0.25] * embeddings.settings.embedding_dimensions)
                    for _ in kwargs["contents"]
                ]
            )

    fake_models = FakeModels()
    monkeypatch.setattr(
        embeddings,
        "get_client",
        lambda: SimpleNamespace(models=fake_models),
    )

    vectors = embeddings.embed_documents(["def first(): pass", "def second(): pass"])

    assert len(vectors) == 2
    assert all(len(vector) == embeddings.settings.embedding_dimensions for vector in vectors)
    assert fake_models.calls[0]["config"].task_type == "RETRIEVAL_DOCUMENT"
    assert fake_models.calls[0]["config"].output_dimensionality == embeddings.settings.embedding_dimensions


def test_gemini_rejects_unexpected_dimensions(monkeypatch):
    class FakeModels:
        def embed_content(self, **kwargs):
            return SimpleNamespace(embeddings=[SimpleNamespace(values=[0.1])])

    monkeypatch.setattr(
        embeddings,
        "get_client",
        lambda: SimpleNamespace(models=FakeModels()),
    )

    with pytest.raises(RuntimeError, match="expected"):
        embeddings.embed_documents(["small input"])
