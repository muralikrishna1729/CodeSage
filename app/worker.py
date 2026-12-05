"""Durable ingestion worker. Run: python -m app.worker"""
import logging, os, signal, threading, time, uuid
from app.ingestion.embed_store import ingest_repo
from app.persistence import job_store
logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(message)s")
log=logging.getLogger("codesage.worker")
POLL=max(1,int(os.getenv("WORKER_POLL_SECONDS","5")))
LEASE=max(30,int(os.getenv("WORKER_LEASE_SECONDS","120")))
HEARTBEAT=max(5,min(LEASE//3,int(os.getenv("WORKER_HEARTBEAT_SECONDS","30"))))
def process_job(job,worker_id):
    jid=job["job_id"]; stop=threading.Event(); lost=threading.Event()
    def beat():
        while not stop.wait(HEARTBEAT):
            if not job_store.heartbeat_job(jid,worker_id,LEASE):
                lost.set(); log.error("Lease lost for %s",jid); return
    thread=threading.Thread(target=beat,name=f"heartbeat-{jid}",daemon=True); thread.start()
    try:
        def progress(stage):
            if not lost.is_set() and not job_store.update_job_stage(jid,worker_id,stage,LEASE): lost.set()
        count=ingest_repo(job["repo_url"],force=bool(job["force_reindex"]),repo_name=job["repo_name"],progress=progress)
        if not lost.is_set() and not job_store.complete_job(jid,worker_id,count):
            log.warning("Lease no longer owned when finalizing %s",jid)
    except Exception as exc:
        log.exception("Job %s failed",jid); job_store.fail_or_retry_job(jid,worker_id,str(exc))
    finally:
        stop.set(); thread.join(timeout=HEARTBEAT+1)
def run_once(worker_id):
    job_store.recover_expired_jobs()
    job=job_store.claim_job(worker_id,LEASE)
    if job is None: return False
    log.info("Claimed %s (%s), attempt %s/%s",job["job_id"],job["repo_name"],job["attempts"],job["max_attempts"])
    process_job(job,worker_id); return True
def main():
    job_store.init_db(); worker_id=os.getenv("WORKER_ID") or "worker-"+uuid.uuid4().hex
    stopping=threading.Event()
    def stop(_sig,_frame): stopping.set()
    signal.signal(signal.SIGTERM,stop); signal.signal(signal.SIGINT,stop)
    log.info("Worker %s polling every %ss",worker_id,POLL)
    while not stopping.is_set():
        try:
            if not run_once(worker_id): stopping.wait(POLL)
        except Exception:
            log.exception("Worker loop error"); stopping.wait(POLL)
if __name__=="__main__": main()
