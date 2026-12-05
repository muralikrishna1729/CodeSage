import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.config import settings


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "test-secret-key")
    return TestClient(routes.app)


def test_health_is_public_and_reports_liveness(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_is_public_and_checks_database_and_qdrant(client, monkeypatch):
    monkeypatch.setattr(routes.job_store, "check_connection", lambda: True)
    monkeypatch.setattr(routes.qdrant_client, "get_collections", lambda: {"collections": []})

    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "qdrant": "ok"},
    }


def test_readiness_returns_503_when_database_is_unavailable(client, monkeypatch):
    def database_unavailable():
        raise RuntimeError("database credentials must not appear in response")

    monkeypatch.setattr(routes.job_store, "check_connection", database_unavailable)
    monkeypatch.setattr(routes.qdrant_client, "get_collections", lambda: {"collections": []})

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "status": "not_ready",
        "checks": {"database": "unavailable", "qdrant": "ok"},
    }
    assert "credentials" not in response.text


def test_readiness_returns_503_when_qdrant_is_unavailable(client, monkeypatch):
    monkeypatch.setattr(routes.job_store, "check_connection", lambda: True)

    def qdrant_unavailable():
        raise RuntimeError("qdrant credentials must not appear in response")

    monkeypatch.setattr(routes.qdrant_client, "get_collections", qdrant_unavailable)

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "status": "not_ready",
        "checks": {"database": "ok", "qdrant": "unavailable"},
    }
    assert "credentials" not in response.text


def test_health_exemption_does_not_disable_api_authentication(client):
    assert client.get("/metrics").status_code == 401
