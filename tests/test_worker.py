import threading

from app import worker
from app.persistence import job_store


def test_process_one_completes_claimed_job(tmp_path, monkeypatch):
    db = tmp_path / "worker.sqlite3"
    monkeypatch.setattr(job_store, "get_db_path", lambda: db)
    job_store.init_db()
    job_store.create_job("job-1", "owner/repo", "https://github.com/owner/repo")
    monkeypatch.setattr(worker.settings, "ingest_lease_seconds", 30)

    calls = {}
    def fake_ingest(url, **kwargs):
        calls["url"] = url
        kwargs["progress"]("Parsing source")
        return 12

    monkeypatch.setattr(worker, "ingest_repo", fake_ingest)
    assert worker.process_one("worker-a") is True
    record = job_store.get_job("job-1")
    assert calls["url"] == "https://github.com/owner/repo"
    assert record["status"] == "done"
    assert record["chunks_stored"] == 12
    assert record["worker_id"] is None


def test_process_one_schedules_retry_on_failure(tmp_path, monkeypatch):
    db = tmp_path / "worker-retry.sqlite3"
    monkeypatch.setattr(job_store, "get_db_path", lambda: db)
    job_store.init_db()
    job_store.create_job("job-2", "owner/repo", "https://github.com/owner/repo", max_attempts=2)
    monkeypatch.setattr(worker.settings, "ingest_lease_seconds", 30)
    monkeypatch.setattr(worker.settings, "ingest_retry_delay_seconds", 0)

    def fail(*args, **kwargs):
        raise RuntimeError("temporary failure")

    monkeypatch.setattr(worker, "ingest_repo", fail)
    assert worker.process_one("worker-a") is True
    record = job_store.get_job("job-2")
    assert record["status"] == "queued"
    assert record["attempts"] == 1
    assert record["error"] == "temporary failure"


def test_process_one_rejects_invalid_persisted_url(tmp_path, monkeypatch):
    db = tmp_path / "worker-invalid.sqlite3"
    monkeypatch.setattr(job_store, "get_db_path", lambda: db)
    job_store.init_db()
    job_store.create_job("job-3", "owner/repo", "https://example.com/owner/repo", max_attempts=1)
    monkeypatch.setattr(worker.settings, "ingest_lease_seconds", 30)
    monkeypatch.setattr(worker.settings, "ingest_retry_delay_seconds", 0)
    monkeypatch.setattr(worker, "ingest_repo", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    assert worker.process_one("worker-a") is True
    assert job_store.get_job("job-3")["status"] == "error"
