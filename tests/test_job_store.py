from concurrent.futures import ThreadPoolExecutor
import time
import pytest

from app.persistence import job_store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    path = tmp_path / "jobs.sqlite3"
    monkeypatch.setattr(job_store, "get_db_path", lambda: path)
    job_store.init_db()
    return job_store


def test_create_job_and_update(store):
    store.create_job("job-1", "owner/repo", "https://github.com/owner/repo", True)
    job = store.get_job("job-1")
    assert job["status"] == "queued"
    assert job["repo_url"] == "https://github.com/owner/repo"
    assert job["force"] == 1
    assert store.update_job("job-1", status="running", stage="Embedding")
    assert store.get_job("job-1")["started_at"] is not None


def test_claim_is_exclusive_across_threads(store):
    for number in range(12):
        store.create_job(f"job-{number}", f"owner/repo-{number}", f"https://github.com/owner/repo-{number}")
    def claim(index):
        return store.claim_job(f"worker-{index}", 60)
    with ThreadPoolExecutor(max_workers=12) as pool:
        claimed = list(pool.map(claim, range(12)))
    ids = [item["job_id"] for item in claimed if item]
    assert len(ids) == len(set(ids)) == 12


def test_lease_recovery_requeues_then_fails_after_attempt_limit(store):
    store.create_job("job-lease", "owner/repo", "https://github.com/owner/repo", max_attempts=2)
    claimed = store.claim_job("worker-a", lease_seconds=1)
    assert claimed["attempts"] == 1
    with job_store._connection() as conn:
        conn.execute(job_store._sql(
            "UPDATE ingestion_jobs SET lease_expires_at = ? WHERE job_id = ?"
        ), (time.time() - 5, "job-lease"))
    assert store.recover_expired_jobs() == 1
    assert store.get_job("job-lease")["status"] == "queued"
    claimed = store.claim_job("worker-b", lease_seconds=1)
    assert claimed["attempts"] == 2
    with job_store._connection() as conn:
        conn.execute(job_store._sql(
            "UPDATE ingestion_jobs SET lease_expires_at = ? WHERE job_id = ?"
        ), (time.time() - 5, "job-lease"))
    assert store.recover_expired_jobs() == 1
    assert store.get_job("job-lease")["status"] == "error"


def test_worker_ownership_guards_updates(store):
    store.create_job("job-owner", "owner/repo", "https://github.com/owner/repo")
    store.claim_job("worker-a")
    assert not store.complete_job("job-owner", "worker-b", 4)
    assert store.update_owned_job("job-owner", "worker-a", stage="Chunking")
    assert store.complete_job("job-owner", "worker-a", 4)
    assert store.get_job("job-owner")["chunks_stored"] == 4


def test_fail_job_retries_with_bounded_attempts(store):
    store.create_job("job-fail", "owner/repo", "https://github.com/owner/repo", max_attempts=2)
    store.claim_job("worker-a")
    assert store.fail_job("job-fail", "worker-a", "temporary", 0)
    assert store.get_job("job-fail")["status"] == "queued"
    store.claim_job("worker-b")
    assert store.fail_job("job-fail", "worker-b", "permanent", 0)
    assert store.get_job("job-fail")["status"] == "error"


def test_postgres_url_normalization_and_placeholder_adapter(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@host/db")
    assert job_store.get_database_url() == "postgresql://user:pass@host/db"
    assert job_store._sql("SELECT * FROM jobs WHERE job_id = ?") == "SELECT * FROM jobs WHERE job_id = %s"


def test_sqlite_is_default_without_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert job_store.get_database_url() is None


def test_postgres_claiming_and_lease_when_configured(monkeypatch):
    import os
    import uuid
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    monkeypatch.setenv("DATABASE_URL", database_url)
    job_store.init_db()
    job_id = "ci-pg-" + uuid.uuid4().hex
    try:
        job_store.create_job(job_id, "owner/repo", "https://github.com/owner/repo")
        first = job_store.claim_job("pg-worker-a", 60)
        assert first is not None and first["job_id"] == job_id
        assert job_store.claim_job("pg-worker-b", 60) is None
        assert job_store.renew_lease(job_id, "pg-worker-a", 60)
        assert not job_store.complete_job(job_id, "pg-worker-b", 1)
        assert job_store.complete_job(job_id, "pg-worker-a", 1)
    finally:
        with job_store._connection() as conn:
            conn.execute(job_store._sql("DELETE FROM ingestion_jobs WHERE job_id = ?"), (job_id,))
