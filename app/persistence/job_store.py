import os, sqlite3, time
from contextlib import contextmanager
from pathlib import Path

def get_database_url():
    url=os.getenv("DATABASE_URL","").strip()
    return "postgresql://"+url[len("postgres://"): ] if url.startswith("postgres://") else (url or None)
def get_db_path():
    return Path(os.getenv("JOB_DB_PATH",str(Path(__file__).resolve().parents[2]/"data"/"codesage_jobs.sqlite3"))).expanduser().resolve()
def _is_postgres(): return get_database_url() is not None
def _sql(s): return s.replace("?","%s") if _is_postgres() else s

@contextmanager
def _connection():
    if _is_postgres():
        import psycopg
        from psycopg.rows import dict_row
        conn=psycopg.connect(get_database_url(),row_factory=dict_row)
    else:
        p=get_db_path(); p.parent.mkdir(parents=True,exist_ok=True)
        conn=sqlite3.connect(str(p),timeout=15); conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
    try:
        yield conn; conn.commit()
    except Exception:
        conn.rollback(); raise
    finally: conn.close()

def check_connection():
    """Execute a lightweight query to verify database connectivity."""
    with _connection() as c:
        c.execute("SELECT 1").fetchone()
    return True


def init_db():
    with _connection() as c:
        if not _is_postgres(): c.execute("PRAGMA journal_mode=WAL")
        c.execute("""CREATE TABLE IF NOT EXISTS ingestion_jobs (
        job_id TEXT PRIMARY KEY, repo_name TEXT NOT NULL, repo_url TEXT NOT NULL DEFAULT '',
        force_reindex INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL CHECK(status IN ('queued','running','done','error')),
        stage TEXT NOT NULL, chunks_stored INTEGER, error TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
        lease_owner TEXT, lease_expires_at DOUBLE PRECISION,
        created_at DOUBLE PRECISION NOT NULL, started_at DOUBLE PRECISION,
        heartbeat_at DOUBLE PRECISION, completed_at DOUBLE PRECISION, updated_at DOUBLE PRECISION)""")
        cols={"repo_url":"TEXT NOT NULL DEFAULT ''","force_reindex":"INTEGER NOT NULL DEFAULT 0","attempts":"INTEGER NOT NULL DEFAULT 0","max_attempts":"INTEGER NOT NULL DEFAULT 3","lease_owner":"TEXT","lease_expires_at":"DOUBLE PRECISION"}
        if _is_postgres():
            for k,v in cols.items(): c.execute(f"ALTER TABLE ingestion_jobs ADD COLUMN IF NOT EXISTS {k} {v}")
        else:
            have={r["name"] for r in c.execute("PRAGMA table_info(ingestion_jobs)")}
            for k,v in cols.items():
                if k not in have: c.execute(f"ALTER TABLE ingestion_jobs ADD COLUMN {k} {v}")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_repo ON ingestion_jobs(repo_name)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_queue ON ingestion_jobs(status,created_at)")

def create_job(job_id,repo_name,repo_url="",force=False,max_attempts=3):
    now=time.time()
    with _connection() as c:
        c.execute(_sql("""INSERT INTO ingestion_jobs
        (job_id,repo_name,repo_url,force_reindex,status,stage,chunks_stored,error,attempts,max_attempts,
         lease_owner,lease_expires_at,created_at,started_at,heartbeat_at,completed_at,updated_at)
        VALUES (?,?,?,?, 'queued','Queued',NULL,NULL,0,?,NULL,NULL,?,NULL,?,NULL,?)"""),
        (job_id,repo_name,repo_url,int(force),max_attempts,now,now,now))

def get_job(job_id):
    with _connection() as c: row=c.execute(_sql("SELECT * FROM ingestion_jobs WHERE job_id=?"),(job_id,)).fetchone()
    return dict(row) if row else None

def claim_job(worker_id,lease_seconds=120):
    now=time.time()
    with _connection() as c:
        if _is_postgres():
            # Serialize only the short claim transaction so same-repository jobs
            # cannot both pass the active-job predicate under READ COMMITTED.
            c.execute("SELECT pg_advisory_xact_lock(42424242)")
            row=c.execute("""SELECT j.* FROM ingestion_jobs j WHERE j.status='queued'
            AND NOT EXISTS (SELECT 1 FROM ingestion_jobs a WHERE a.repo_name=j.repo_name
            AND a.status='running' AND a.lease_expires_at>%s)
            ORDER BY j.created_at LIMIT 1 FOR UPDATE SKIP LOCKED""",(now,)).fetchone()
        else:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("""SELECT j.* FROM ingestion_jobs j WHERE j.status='queued'
            AND NOT EXISTS (SELECT 1 FROM ingestion_jobs a WHERE a.repo_name=j.repo_name
            AND a.status='running' AND a.lease_expires_at>?)
            ORDER BY j.created_at LIMIT 1""",(now,)).fetchone()
        if not row: return None
        jid=row["job_id"]; exp=now+lease_seconds
        c.execute(_sql("""UPDATE ingestion_jobs SET status='running',stage='Starting ingestion',
        attempts=attempts+1,lease_owner=?,lease_expires_at=?,started_at=COALESCE(started_at,?),
        heartbeat_at=?,updated_at=?,error=NULL WHERE job_id=? AND status='queued'"""),
        (worker_id,exp,now,now,now,jid))
        return dict(c.execute(_sql("SELECT * FROM ingestion_jobs WHERE job_id=?"),(jid,)).fetchone())

def heartbeat_job(job_id,worker_id,lease_seconds=120,stage=None):
    now=time.time(); sets=["heartbeat_at=?","lease_expires_at=?","updated_at=?"]; vals=[now,now+lease_seconds,now]
    if stage is not None: sets.append("stage=?"); vals.append(stage[:300])
    vals.extend([job_id,worker_id])
    with _connection() as c:
        cur=c.execute(_sql(f"UPDATE ingestion_jobs SET {','.join(sets)} WHERE job_id=? AND status='running' AND lease_owner=?"),vals)
        return cur.rowcount==1
def update_job_stage(job_id,worker_id,stage,lease_seconds=120):
    return heartbeat_job(job_id,worker_id,lease_seconds,stage)
def complete_job(job_id,worker_id,chunks_stored):
    now=time.time()
    with _connection() as c:
        cur=c.execute(_sql("""UPDATE ingestion_jobs SET status='done',stage=?,chunks_stored=?,error=NULL,
        completed_at=?,heartbeat_at=?,updated_at=?,lease_owner=NULL,lease_expires_at=NULL
        WHERE job_id=? AND status='running' AND lease_owner=?"""),
        (f"Indexed {chunks_stored} chunks",chunks_stored,now,now,now,job_id,worker_id))
        return cur.rowcount==1
def fail_or_retry_job(job_id,worker_id,error):
    now=time.time()
    with _connection() as c:
        cur=c.execute(_sql("""UPDATE ingestion_jobs SET
        status=CASE WHEN attempts<max_attempts THEN 'queued' ELSE 'error' END,
        stage=CASE WHEN attempts<max_attempts THEN 'Retry queued' ELSE 'Failed' END,
        error=?,completed_at=CASE WHEN attempts<max_attempts THEN NULL ELSE ? END,
        heartbeat_at=?,updated_at=?,lease_owner=NULL,lease_expires_at=NULL
        WHERE job_id=? AND status='running' AND lease_owner=?"""),
        (str(error)[:4000],now,now,now,job_id,worker_id))
        return cur.rowcount==1
def recover_expired_jobs():
    now=time.time()
    with _connection() as c:
        cur=c.execute(_sql("""UPDATE ingestion_jobs SET
        status=CASE WHEN attempts<max_attempts THEN 'queued' ELSE 'error' END,
        stage=CASE WHEN attempts<max_attempts THEN 'Recovered expired worker lease' ELSE 'Failed: worker lease expired' END,
        error='Worker lease expired before completion',
        completed_at=CASE WHEN attempts<max_attempts THEN NULL ELSE ? END,
        lease_owner=NULL,lease_expires_at=NULL,updated_at=?,heartbeat_at=?
        WHERE status='running' AND lease_expires_at<=?"""),(now,now,now,now))
        return cur.rowcount
def update_job(job_id,**fields):
    allowed={"status","stage","chunks_stored","error"}
    if set(fields)-allowed: raise ValueError(f"Unsupported job fields: {sorted(set(fields)-allowed)}")
    if not fields: return False
    now=time.time(); sets=[]; vals=[]
    for k,v in fields.items(): sets.append(f"{k}=?"); vals.append(v)
    sets.extend(["updated_at=?","heartbeat_at=?"]); vals.extend([now,now])
    if fields.get("status")=="running": sets.append("started_at=COALESCE(started_at,?)"); vals.append(now)
    if fields.get("status") in ("done","error"):
        sets.extend(["completed_at=?","lease_owner=NULL","lease_expires_at=NULL"]); vals.append(now)
    vals.append(job_id)
    with _connection() as c:
        cur=c.execute(_sql(f"UPDATE ingestion_jobs SET {','.join(sets)} WHERE job_id=?"),vals)
        return cur.rowcount>0
def mark_interrupted_jobs():
    """Legacy helper retained for compatibility; never call during service startup."""
    now=time.time()
    with _connection() as c:
        cur=c.execute(_sql("""UPDATE ingestion_jobs SET status='error',stage='Interrupted by backend restart',
        error='Backend restarted before ingestion completed',completed_at=?,heartbeat_at=?,updated_at=?,
        lease_owner=NULL,lease_expires_at=NULL WHERE status IN ('queued','running')"""),(now,now,now))
        return cur.rowcount
