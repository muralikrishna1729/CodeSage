"""Durable ingestion worker.

Continuous mode (Docker/VM):
    python -m app.worker

One-shot mode (scheduled GitHub Actions runner):
    python -m app.worker --once
"""
import argparse
import logging
import os
import signal
import threading
import time
import uuid

from app.ingestion.embed_store import ingest_repo
from app.persistence import job_store

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("codesage.worker")

POLL = max(1, int(os.getenv("WORKER_POLL_SECONDS", "5")))
LEASE = max(30, int(os.getenv("WORKER_LEASE_SECONDS", "120")))
HEARTBEAT = max(
    5,
    min(LEASE // 3, int(os.getenv("WORKER_HEARTBEAT_SECONDS", "30"))),
)


def process_job(job, worker_id):
    """Process one claimed job and return a stable execution outcome."""
    job_id = job["job_id"]
    stop = threading.Event()
    lease_lost = threading.Event()

    def heartbeat():
        while not stop.wait(HEARTBEAT):
            try:
                renewed = job_store.heartbeat_job(job_id, worker_id, LEASE)
            except Exception:
                log.exception("Heartbeat failed for job %s", job_id)
                lease_lost.set()
                return
            if not renewed:
                lease_lost.set()
                log.error("Lease lost for job %s", job_id)
                return

    heartbeat_thread = threading.Thread(
        target=heartbeat,
        name=f"heartbeat-{job_id}",
        daemon=True,
    )
    heartbeat_thread.start()

    outcome = "lease_lost"
    try:
        def progress(stage):
            if lease_lost.is_set():
                return
            if not job_store.update_job_stage(job_id, worker_id, stage, LEASE):
                lease_lost.set()

        chunks = ingest_repo(
            job["repo_url"],
            force=bool(job["force_reindex"]),
            repo_name=job["repo_name"],
            progress=progress,
        )

        if lease_lost.is_set():
            log.warning("Job %s finished after its lease was lost", job_id)
        elif job_store.complete_job(job_id, worker_id, chunks):
            outcome = "completed"
        else:
            log.warning("Lease no longer owned when finalizing job %s", job_id)
    except Exception as exc:
        log.exception("Job %s failed", job_id)
        if lease_lost.is_set():
            outcome = "lease_lost"
        elif job_store.fail_or_retry_job(job_id, worker_id, str(exc)):
            outcome = "retry_or_failed"
        else:
            outcome = "lease_lost"
    finally:
        stop.set()
        heartbeat_thread.join(timeout=HEARTBEAT + 1)

    return outcome


def run_once(worker_id):
    """Recover stale leases, then process at most one queued job."""
    job_store.recover_expired_jobs()
    job = job_store.claim_job(worker_id, LEASE)
    if job is None:
        log.info("No queued ingestion jobs")
        return "idle"

    log.info(
        "Claimed %s (%s), attempt %s/%s",
        job["job_id"],
        job["repo_name"],
        job["attempts"],
        job["max_attempts"],
    )
    return process_job(job, worker_id)


def run_continuously(worker_id):
    stopping = threading.Event()

    def stop(_sig, _frame):
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("Worker %s polling every %ss", worker_id, POLL)

    while not stopping.is_set():
        try:
            run_once(worker_id)
        except Exception:
            log.exception("Worker loop error")
        stopping.wait(POLL)


def main():
    parser = argparse.ArgumentParser(description="CodeSage ingestion worker")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one queued job and exit",
    )
    args = parser.parse_args()

    job_store.init_db()
    worker_id = os.getenv("WORKER_ID") or f"worker-{uuid.uuid4().hex}"

    if args.once:
        outcome = run_once(worker_id)
        if outcome in ("retry_or_failed", "lease_lost"):
            raise SystemExit(1)
        return

    run_continuously(worker_id)


if __name__ == "__main__":
    main()
