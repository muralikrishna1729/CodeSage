import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import routes
from app.config import settings


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "test-secret-key")
    monkeypatch.setattr(routes, "list_ingested_repos", lambda: [])
    return TestClient(routes.app)


def test_missing_api_key(client):
    assert client.get("/repos").status_code == 401


def test_invalid_api_key(client):
    assert client.get("/repos", headers={"X-API-Key": "wrong-key"}).status_code == 401


def test_valid_api_key(client):
    response = client.get("/repos", headers={"X-API-Key": "test-secret-key"})
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize("url", [
    "http://github.com/owner/repo",
    "https://gitlab.com/owner/repo",
    "https://github.com/owner",
    "https://github.com/owner/repo/extra",
    "https://user:pass@github.com/owner/repo",
    "https://github.com:8443/owner/repo",
    "https://github.com/owner/repo?ref=main",
    "https://github.com/owner/repo#readme",
])
def test_reject_invalid_github_url(url):
    with pytest.raises(HTTPException) as exc:
        routes.validate_github_url(url)
    assert exc.value.status_code == 400


def test_accept_valid_github_url():
    routes.validate_github_url("https://github.com/owner/repo")


def test_unconfigured_api_key_fails_closed(client, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    assert client.get("/repos").status_code == 503


def test_ingest_endpoint_rejects_invalid_url_without_queueing(client, monkeypatch):
    def queue_must_not_run(*args, **kwargs):
        raise AssertionError("Invalid URLs must never be queued")

    monkeypatch.setattr(routes.job_store, "create_job", queue_must_not_run)
    response = client.post(
        "/ingest",
        json={"repo_url": "http://github.com/owner/repo"},
        headers={"X-API-Key": "test-secret-key"},
    )
    assert response.status_code == 400


def test_ingest_endpoint_persists_job_and_returns_202(client, monkeypatch):
    captured = {}

    def fake_create_job(job_id, repo_name, repo_url="", force=False, **kwargs):
        captured.update(job_id=job_id, repo_name=repo_name, repo_url=repo_url, force=force)

    monkeypatch.setattr(routes.job_store, "create_job", fake_create_job)
    response = client.post(
        "/ingest/async",
        json={"repo_url": "https://github.com/owner/repo", "force": True},
        headers={"X-API-Key": "test-secret-key"},
    )
    assert response.status_code == 202
    assert response.json()["repo_name"] == "owner/repo"
    assert captured["repo_url"] == "https://github.com/owner/repo"
    assert captured["force"] is True


def test_queue_unavailable_returns_503(client, monkeypatch):
    def fail_queue(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(routes.job_store, "create_job", fail_queue)
    response = client.post(
        "/ingest/async",
        json={"repo_url": "https://github.com/owner/repo"},
        headers={"X-API-Key": "test-secret-key"},
    )
    assert response.status_code == 503


def test_chat_request_rejects_oversized_question():
    with pytest.raises(ValidationError):
        routes.ChatRequest(question="x" * 6001, repo_name="owner/repo")


def test_chat_request_rejects_too_many_history_messages():
    history = [{"role": "user", "content": "hello"} for _ in range(13)]
    with pytest.raises(ValidationError):
        routes.ChatRequest(question="Explain the entry point", repo_name="owner/repo", history=history)


def test_ingest_request_rejects_oversized_repository_url():
    with pytest.raises(ValidationError):
        routes.IngestRequest(repo_url="https://github.com/" + ("a" * 400) + "/repo")
