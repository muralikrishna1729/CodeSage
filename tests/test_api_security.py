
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
    monkeypatch.setattr(routes, "warmup", lambda: 0.0)

    return TestClient(routes.app)


def test_missing_api_key(client):
    response = client.get("/repos")

    assert response.status_code == 401


def test_invalid_api_key(client):
    response = client.get(
        "/repos",
        headers={"X-API-Key": "wrong-key"},
    )

    assert response.status_code == 401


def test_valid_api_key(client):
    response = client.get(
        "/repos",
        headers={"X-API-Key": "test-secret-key"},
    )

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/owner/repo",
        "https://gitlab.com/owner/repo",
        "https://github.com/owner",
        "https://github.com/owner/repo/extra",
        "https://user:pass@github.com/owner/repo",
        "https://github.com:8443/owner/repo",
        "https://github.com/owner/repo?ref=main",
        "https://github.com/owner/repo#readme",
    ],
)
def test_reject_invalid_github_url(url):
    with pytest.raises(HTTPException) as exc:
        routes.validate_github_url(url)

    assert exc.value.status_code == 400


def test_accept_valid_github_url():
    routes.validate_github_url(
        "https://github.com/owner/repo"
    )

def test_unconfigured_api_key_fails_closed(client, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")

    response = client.get("/repos")

    assert response.status_code == 503


def test_ingest_endpoint_rejects_invalid_url(client, monkeypatch):
    def ingestion_must_not_run(*args, **kwargs):
        raise AssertionError("Ingestion must not run for an invalid URL")

    monkeypatch.setattr(routes, "ingest_repo", ingestion_must_not_run)

    response = client.post(
        "/ingest",
        json={
            "repo_url": "http://github.com/owner/repo",
            "force": False,
        },
        headers={"X-API-Key": "test-secret-key"},
    )

    assert response.status_code == 400


def test_chat_request_rejects_oversized_question():
    with pytest.raises(ValidationError):
        routes.ChatRequest(question="x" * 6_001, repo_name="owner/repo")


def test_chat_request_rejects_too_many_history_messages():
    history = [{"role": "user", "content": "hello"} for _ in range(13)]
    with pytest.raises(ValidationError):
        routes.ChatRequest(
            question="Explain the entry point",
            repo_name="owner/repo",
            history=history,
        )


def test_ingest_request_rejects_oversized_repository_url():
    with pytest.raises(ValidationError):
        routes.IngestRequest(repo_url="https://github.com/" + ("a" * 400) + "/repo")


def test_async_ingestion_persists_job_without_running_ingestion(client, monkeypatch):
    recorded = {}
    monkeypatch.setattr(routes.job_store, "create_job",
                        lambda *args, **kwargs: recorded.update(args=args, kwargs=kwargs))
    monkeypatch.setattr(routes, "ingest_repo",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("API must not ingest")))
    response = client.post(
        "/ingest/async",
        json={"repo_url": "https://github.com/owner/repo", "force": True},
        headers={"X-API-Key": "test-secret-key"},
    )
    assert response.status_code == 202
    assert recorded["args"][1:4] == ("owner/repo", "https://github.com/owner/repo", True)
