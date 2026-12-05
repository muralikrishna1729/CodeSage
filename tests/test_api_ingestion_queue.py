import pytest
from fastapi.testclient import TestClient
from app.api import routes
from app.config import settings


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "api_key", "test-secret-key")
    monkeypatch.setattr(routes, "warmup", lambda: 0.0)
    monkeypatch.setattr(routes.job_store, "init_db", lambda: None)
    return TestClient(routes.app)


def test_async_ingestion_only_persists_job(client, monkeypatch):
    calls = {}
    def create_job(*args, **kwargs):
        calls["args"] = args
        calls["kwargs"] = kwargs
    monkeypatch.setattr(routes.job_store, "create_job", create_job)
    def forbidden(*args, **kwargs):
        raise AssertionError("API must not execute ingestion")
    monkeypatch.setattr(routes, "ingest_repo", forbidden)

    response = client.post("/ingest/async",
        json={"repo_url": "https://github.com/owner/repo", "force": True},
        headers={"X-API-Key": "test-secret-key"})
    assert response.status_code == 202
    assert calls["args"][1] == "owner/repo"
    assert calls["args"][2] == "https://github.com/owner/repo"
    assert calls["args"][3] is True


def test_async_ingestion_rejects_invalid_url(client):
    response = client.post("/ingest/async", json={"repo_url": "http://github.com/owner/repo"},
        headers={"X-API-Key": "test-secret-key"})
    assert response.status_code == 400
