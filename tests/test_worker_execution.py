from unittest.mock import Mock

import pytest

from app import worker


@pytest.fixture
def claimed_job():
    return {
        "job_id": "job-123",
        "repo_name": "owner/repo",
        "repo_url": "https://github.com/owner/repo",
        "force_reindex": False,
        "attempts": 1,
        "max_attempts": 3,
    }


def test_run_once_returns_idle_when_queue_is_empty(monkeypatch):
    recover = Mock()
    claim = Mock(return_value=None)
    monkeypatch.setattr(worker.job_store, "recover_expired_jobs", recover)
    monkeypatch.setattr(worker.job_store, "claim_job", claim)

    assert worker.run_once("runner-1") == "idle"
    recover.assert_called_once_with()
    claim.assert_called_once_with("runner-1", worker.LEASE)


def test_run_once_processes_exactly_one_claimed_job(monkeypatch, claimed_job):
    monkeypatch.setattr(worker.job_store, "recover_expired_jobs", Mock())
    monkeypatch.setattr(worker.job_store, "claim_job", Mock(return_value=claimed_job))
    process = Mock(return_value="completed")
    monkeypatch.setattr(worker, "process_job", process)

    assert worker.run_once("runner-1") == "completed"
    process.assert_called_once_with(claimed_job, "runner-1")


def test_process_job_completes_successfully(monkeypatch, claimed_job):
    monkeypatch.setattr(worker, "HEARTBEAT", 60)
    ingest = Mock(return_value=42)
    complete = Mock(return_value=True)
    monkeypatch.setattr(worker, "ingest_repo", ingest)
    monkeypatch.setattr(worker.job_store, "complete_job", complete)
    monkeypatch.setattr(worker.job_store, "update_job_stage", Mock(return_value=True))

    outcome = worker.process_job(claimed_job, "runner-1")

    assert outcome == "completed"
    ingest.assert_called_once()
    complete.assert_called_once_with("job-123", "runner-1", 42)


def test_process_job_requeues_after_ingestion_error(monkeypatch, claimed_job):
    monkeypatch.setattr(worker, "HEARTBEAT", 60)
    monkeypatch.setattr(
        worker, "ingest_repo", Mock(side_effect=RuntimeError("temporary failure"))
    )
    retry = Mock(return_value=True)
    monkeypatch.setattr(worker.job_store, "fail_or_retry_job", retry)

    outcome = worker.process_job(claimed_job, "runner-1")

    assert outcome == "retry_or_failed"
    retry.assert_called_once_with("job-123", "runner-1", "temporary failure")


def test_process_job_reports_lost_lease_when_completion_is_rejected(
    monkeypatch, claimed_job
):
    monkeypatch.setattr(worker, "HEARTBEAT", 60)
    monkeypatch.setattr(worker, "ingest_repo", Mock(return_value=10))
    monkeypatch.setattr(worker.job_store, "update_job_stage", Mock(return_value=True))
    monkeypatch.setattr(worker.job_store, "complete_job", Mock(return_value=False))

    assert worker.process_job(claimed_job, "runner-1") == "lease_lost"


def test_process_job_does_not_retry_if_lease_was_lost(monkeypatch, claimed_job):
    monkeypatch.setattr(worker, "HEARTBEAT", 60)
    monkeypatch.setattr(
        worker, "ingest_repo", Mock(side_effect=RuntimeError("ingestion failed"))
    )
    monkeypatch.setattr(worker.job_store, "fail_or_retry_job", Mock(return_value=False))

    assert worker.process_job(claimed_job, "runner-1") == "lease_lost"
