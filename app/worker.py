"""Standalone, restart-safe ingestion worker process."""
import logging
import os
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app.config import settings
from app.ingestion.embed_store import ingest_repo
from app.persistence import job_store

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("codesage.worker")
_STOP = threading.Event()


def _validate_public_github_url(url: str) -> None:
    from urllib.parse import urlparse
    parsed = urlparse(url or "")
    if (parsed.scheme != "https" or parsed.hostname != "github.com"
            or parsed.username or parsed.password or parsed.port is not None
            or parsed.query or parsed.fragment):
        raise ValueError("Stored ingestion URL is not a plain HTTPS GitHub URL")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        raise ValueError("Stored ingestion URL must identify one GitHub repository")


def process_one(worker_id: str) -> bool:
    job = job_store.claim_job(worker_id, settings.ingest_lease_seconds)
    if job is None:
        return False
    job_id = job["job_id"]
    repo_url = job.get("repo_url")
    if not repo_url:
        job_store.fail_job(job_id, worker_id, "Job is missing its repository URL", 0)
        return True

    heartbeat_stop = threading.Event()

    def heartbeat():
        interval = max(1, settings.ingest_lease_seconds // 3)
        while not heartbeat_stop.wait(interval):
            try:
                if not job_store.renew_lease(job_id, worker_id, settings.ingest_lease_seconds):
                    logger.warning("Lease ownership lost for job %s", job_id)
                    return
            except Exception:
                logger.exception("Lease renewal failed for job %s", job_id)

    heartbeat_thread = threading.Thread(target=heartbeat, name=f"heartbeat-{job_id}", daemon=True)
    heartbeat_thread.start()

    def progress(stage: str):
        if not job_store.update_owned_job(job_id, worker_id, settings.ingest_lease_seconds, stage=stage):
            raise RuntimeError("Worker no longer owns this ingestion job")

    try:
        _validate_public_github_url(repo_url)
        logger.info("Starting ingestion job %s for %s", job_id, job["repo_name"])
        count = ingest_repo(
            repo_url,
            force=bool(job.get("force")),
            repo_name=job["repo_name"],
            progress=progress,
        )
        if not job_store.complete_job(job_id, worker_id, count):
            logger.warning("Could not complete job %s because its lease is no longer owned", job_id)
    except Exception as exc:
        logger.exception("Ingestion job %s failed", job_id)
        job_store.fail_job(job_id, worker_id, str(exc), settings.ingest_retry_delay_seconds)
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=2)
    return True


def _worker_loop(index: int):
    worker_id = f"{socket.gethostname()}-{os.getpid()}-{index}"
    poll = settings.ingest_poll_interval_seconds
    while not _STOP.is_set():
        try:
            job_store.recover_expired_jobs()
            worked = process_one(worker_id)
            if not worked:
                _STOP.wait(poll)
        except Exception:
            logger.exception("Worker loop failed")
            _STOP.wait(min(30, max(2, poll)))


def main():
    job_store.init_db()
    concurrency = settings.ingest_worker_concurrency
    logger.info("Starting %s ingestion worker(s)", concurrency)

    def stop_handler(_signum, _frame):
        _STOP.set()

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="codesage-worker") as pool:
        futures = [pool.submit(_worker_loop, index) for index in range(concurrency)]
        for future in futures:
            future.result()
    logger.info("Ingestion worker stopped cleanly")


if __name__ == "__main__":
    main()
