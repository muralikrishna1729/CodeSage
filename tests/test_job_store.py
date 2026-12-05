from concurrent.futures import ThreadPoolExecutor
import pytest
from app.persistence import job_store

@pytest.fixture
def store(tmp_path,monkeypatch):
    monkeypatch.delenv("DATABASE_URL",raising=False)
    monkeypatch.setattr(job_store,"get_db_path",lambda:tmp_path/"jobs.sqlite3")
    job_store.init_db()
    return job_store

def test_create_claim_and_complete(store):
    store.create_job("j1","owner/repo","https://github.com/owner/repo",True)
    job=store.claim_job("worker-a",60)
    assert job["repo_url"]=="https://github.com/owner/repo" and job["attempts"]==1
    assert store.complete_job("j1","worker-a",21)
    saved=store.get_job("j1")
    assert saved["status"]=="done" and saved["chunks_stored"]==21

def test_same_repo_is_not_claimed_twice(store):
    store.create_job("j1","owner/repo","https://github.com/owner/repo")
    store.create_job("j2","owner/repo","https://github.com/owner/repo")
    assert store.claim_job("a",60)["job_id"]=="j1"
    assert store.claim_job("b",60) is None

def test_different_repos_can_be_claimed_concurrently(store):
    store.create_job("j1","owner/a","https://github.com/owner/a")
    store.create_job("j2","owner/b","https://github.com/owner/b")
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs=list(pool.map(store.claim_job,["a","b"]))
    assert {j["repo_name"] for j in jobs if j}=={"owner/a","owner/b"}

def test_heartbeat_is_owner_checked(store):
    store.create_job("j1","owner/repo","https://github.com/owner/repo")
    store.claim_job("a",60)
    assert store.heartbeat_job("j1","a",60,"Embedding")
    assert store.get_job("j1")["stage"]=="Embedding"
    assert not store.heartbeat_job("j1","other",60)

def test_retry_budget(store):
    store.create_job("j1","owner/repo","url",max_attempts=2)
    store.claim_job("a",60)
    assert store.fail_or_retry_job("j1","a","temporary")
    assert store.get_job("j1")["status"]=="queued"
    store.claim_job("b",60)
    assert store.fail_or_retry_job("j1","b","permanent")
    assert store.get_job("j1")["status"]=="error"

def test_expired_lease_recovery(store):
    store.create_job("j1","owner/repo","url",max_attempts=2)
    store.claim_job("a",60)
    with job_store._connection() as c:
        c.execute("UPDATE ingestion_jobs SET lease_expires_at=0 WHERE job_id=?",("j1",))
    assert store.recover_expired_jobs()==1
    assert store.get_job("j1")["status"]=="queued"

def test_expired_lease_exhausts_attempts(store):
    store.create_job("j1","owner/repo","url",max_attempts=1)
    store.claim_job("a",60)
    with job_store._connection() as c:
        c.execute("UPDATE ingestion_jobs SET lease_expires_at=0 WHERE job_id=?",("j1",))
    store.recover_expired_jobs()
    assert store.get_job("j1")["status"]=="error"

def test_legacy_mark_interrupted(store):
    store.create_job("j1","owner/repo")
    assert store.mark_interrupted_jobs()==1
    assert store.get_job("j1")["status"]=="error"

def test_postgres_url_normalization(monkeypatch):
    monkeypatch.setenv("DATABASE_URL","postgres://user:pass@host/db")
    assert job_store.get_database_url()=="postgresql://user:pass@host/db"
    assert job_store._sql("x = ?")=="x = %s"
