import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


def get_database_url() -> str | None:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        return None
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    return url


def get_db_path() -> Path:
    configured_path = os.getenv("JOB_DB_PATH")
    if configured_path:
        return Path(configured_path).expanduser().resolve()
    return Path(__file__).resolve().parents[2] / "data" / "codesage_jobs.sqlite3"


def _is_postgres() -> bool:
    return get_database_url() is not None


def _sql(statement: str) -> str:
    return statement.replace("?", "%s") if _is_postgres() else statement


@contextmanager
def _connection() -> Iterator[Any]:
    database_url = get_database_url()
    if database_url:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("PostgreSQL is configured but psycopg is not installed") from exc
        connection = psycopg.connect(database_url, row_factory=dict_row)
    else:
        path = get_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(path), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db() -> None:
    """Create the queue schema and safely add columns to existing installations."""
    with _connection() as conn:
        if not _is_postgres():
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ingestion_jobs (
                job_id TEXT PRIMARY KEY,
                repo_name TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'done', 'error')),
                stage TEXT NOT NULL,
                chunks_stored INTEGER,
                error TEXT,
                created_at DOUBLE PRECISION NOT NULL,
                started_at DOUBLE PRECISION,
                heartbeat_at DOUBLE PRECISION,
                completed_at DOUBLE PRECISION,
                updated_at DOUBLE PRECISION NOT NULL
            )
        """)
        additions = {
            "repo_url": "TEXT",
            "force": "INTEGER NOT NULL DEFAULT 0",
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "max_attempts": "INTEGER NOT NULL DEFAULT 3",
            "worker_id": "TEXT",
            "lease_expires_at": "DOUBLE PRECISION",
            "next_attempt_at": "DOUBLE PRECISION",
        }
        if _is_postgres():
            for name, declaration in additions.items():
                conn.execute(f"ALTER TABLE ingestion_jobs ADD COLUMN IF NOT EXISTS {name} {declaration}")
        else:
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(ingestion_jobs)").fetchall()}
            for name, declaration in additions.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE ingestion_jobs ADD COLUMN {name} {declaration}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_repo ON ingestion_jobs(repo_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_queue ON ingestion_jobs(status, next_attempt_at, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_lease ON ingestion_jobs(status, lease_expires_at)")


def create_job(job_id: str, repo_name: str, repo_url: str | None = None,
               force: bool = False, max_attempts: int = 3) -> None:
    now = time.time()
    with _connection() as conn:
        conn.execute(_sql("""
            INSERT INTO ingestion_jobs (
                job_id, repo_name, status, stage, chunks_stored, error,
                created_at, started_at, heartbeat_at, completed_at, updated_at,
                repo_url, force, attempts, max_attempts, worker_id,
                lease_expires_at, next_attempt_at
            ) VALUES (?, ?, 'queued', 'Queued', NULL, NULL, ?, NULL, ?, NULL, ?,
                      ?, ?, 0, ?, NULL, NULL, ?)
        """), (job_id, repo_name, now, now, now, repo_url, int(force), max_attempts, now))


def update_job(job_id: str, **fields: Any) -> bool:
    allowed = {"status", "stage", "chunks_stored", "error"}
    invalid = set(fields) - allowed
    if invalid:
        raise ValueError(f"Unsupported job fields: {sorted(invalid)}")
    if not fields:
        return False
    now = time.time()
    assignments, values = [], []
    for key, value in fields.items():
        assignments.append(f"{key} = ?")
        values.append(value)
    assignments.extend(["updated_at = ?", "heartbeat_at = ?"])
    values.extend([now, now])
    if fields.get("status") == "running":
        assignments.append("started_at = COALESCE(started_at, ?)")
        values.append(now)
    if fields.get("status") in {"done", "error"}:
        assignments.append("completed_at = ?")
        values.append(now)
    values.append(job_id)
    with _connection() as conn:
        cur = conn.execute(_sql(
            f"UPDATE ingestion_jobs SET {', '.join(assignments)} WHERE job_id = ?"
        ), values)
        return cur.rowcount > 0


def get_job(job_id: str) -> dict | None:
    with _connection() as conn:
        row = conn.execute(_sql("SELECT * FROM ingestion_jobs WHERE job_id = ?"), (job_id,)).fetchone()
    return dict(row) if row else None


def claim_job(worker_id: str, lease_seconds: int = 90) -> dict | None:
    """Atomically claim one eligible job. PostgreSQL workers coordinate via SKIP LOCKED."""
    now = time.time()
    with _connection() as conn:
        if _is_postgres():
            row = conn.execute("""
                SELECT * FROM ingestion_jobs
                WHERE status = 'queued' AND (next_attempt_at IS NULL OR next_attempt_at <= %s)
                  AND NOT EXISTS (
                    SELECT 1 FROM ingestion_jobs active
                    WHERE active.repo_name = ingestion_jobs.repo_name AND active.status = 'running'
                  )
                ORDER BY created_at
                LIMIT 1 FOR UPDATE SKIP LOCKED
            """, (now,)).fetchone()
        else:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("""
                SELECT * FROM ingestion_jobs
                WHERE status = 'queued' AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                  AND NOT EXISTS (
                    SELECT 1 FROM ingestion_jobs active
                    WHERE active.repo_name = ingestion_jobs.repo_name AND active.status = 'running'
                  )
                ORDER BY created_at LIMIT 1
            """, (now,)).fetchone()
        if row is None:
            return None
        if _is_postgres():
            # Serialize claims by repository as well as by job row. The second
            # check is made after acquiring the transaction-scoped advisory lock.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                         (row["repo_name"],))
            active = conn.execute("""
                SELECT 1 FROM ingestion_jobs
                WHERE repo_name = %s AND status = 'running' AND job_id <> %s
                LIMIT 1
            """, (row["repo_name"], row["job_id"])).fetchone()
            if active is not None:
                return None
        job_id = row["job_id"]
        cur = conn.execute(_sql("""
            UPDATE ingestion_jobs
            SET status = 'running', stage = 'Starting ...',
                attempts = attempts + 1, worker_id = ?, lease_expires_at = ?,
                started_at = COALESCE(started_at, ?), heartbeat_at = ?, updated_at = ?,
                error = NULL, completed_at = NULL
            WHERE job_id = ? AND status = 'queued'
        """), (worker_id, now + lease_seconds, now, now, now, job_id))
        if cur.rowcount != 1:
            return None
        claimed = conn.execute(_sql("SELECT * FROM ingestion_jobs WHERE job_id = ?"), (job_id,)).fetchone()
        return dict(claimed)


def renew_lease(job_id: str, worker_id: str, lease_seconds: int = 90) -> bool:
    now = time.time()
    with _connection() as conn:
        cur = conn.execute(_sql("""
            UPDATE ingestion_jobs
            SET lease_expires_at = ?, heartbeat_at = ?, updated_at = ?
            WHERE job_id = ? AND status = 'running' AND worker_id = ?
        """), (now + lease_seconds, now, now, job_id, worker_id))
        return cur.rowcount == 1


def update_owned_job(job_id: str, worker_id: str, lease_seconds: int = 90, **fields: Any) -> bool:
    allowed = {"stage", "chunks_stored"}
    invalid = set(fields) - allowed
    if invalid:
        raise ValueError(f"Unsupported worker update fields: {sorted(invalid)}")
    if not fields:
        return False
    now = time.time()
    assignments, values = [], []
    for key, value in fields.items():
        assignments.append(f"{key} = ?")
        values.append(value)
    assignments.extend(["heartbeat_at = ?", "lease_expires_at = ?", "updated_at = ?"])
    values.extend([now, now + lease_seconds, now, job_id, worker_id])
    with _connection() as conn:
        cur = conn.execute(_sql(f"""
            UPDATE ingestion_jobs SET {', '.join(assignments)}
            WHERE job_id = ? AND status = 'running' AND worker_id = ?
        """), values)
        return cur.rowcount == 1


def complete_job(job_id: str, worker_id: str, chunks_stored: int) -> bool:
    now = time.time()
    with _connection() as conn:
        cur = conn.execute(_sql("""
            UPDATE ingestion_jobs
            SET status = 'done', stage = ?, chunks_stored = ?, error = NULL,
                completed_at = ?, heartbeat_at = ?, updated_at = ?,
                worker_id = NULL, lease_expires_at = NULL
            WHERE job_id = ? AND status = 'running' AND worker_id = ?
        """), (f"Indexed {chunks_stored} chunks", chunks_stored, now, now, now, job_id, worker_id))
        return cur.rowcount == 1


def fail_job(job_id: str, worker_id: str, error: str, retry_delay_seconds: int = 15) -> bool:
    now = time.time()
    message = (error or "Ingestion failed")[:2000]
    with _connection() as conn:
        row = conn.execute(_sql("""
            SELECT attempts, max_attempts FROM ingestion_jobs
            WHERE job_id = ? AND status = 'running' AND worker_id = ?
        """), (job_id, worker_id)).fetchone()
        if row is None:
            return False
        terminal = row["attempts"] >= row["max_attempts"]
        status = "error" if terminal else "queued"
        stage = "Failed" if terminal else "Retry scheduled"
        completed = now if terminal else None
        next_attempt = None if terminal else now + max(0, retry_delay_seconds)
        cur = conn.execute(_sql("""
            UPDATE ingestion_jobs
            SET status = ?, stage = ?, error = ?, completed_at = ?,
                next_attempt_at = ?, worker_id = NULL, lease_expires_at = NULL,
                heartbeat_at = ?, updated_at = ?
            WHERE job_id = ? AND status = 'running' AND worker_id = ?
        """), (status, stage, message, completed, next_attempt, now, now, job_id, worker_id))
        return cur.rowcount == 1


def recover_expired_jobs() -> int:
    """Requeue abandoned leases, or fail jobs that exhausted their retry budget."""
    now = time.time()
    with _connection() as conn:
        cur = conn.execute(_sql("""
            UPDATE ingestion_jobs
            SET status = CASE WHEN attempts >= max_attempts THEN 'error' ELSE 'queued' END,
                stage = CASE WHEN attempts >= max_attempts THEN 'Failed after worker lease expired' ELSE 'Recovered after worker lease expired' END,
                error = 'Worker lease expired before completion',
                completed_at = CASE WHEN attempts >= max_attempts THEN ? ELSE NULL END,
                next_attempt_at = CASE WHEN attempts >= max_attempts THEN NULL ELSE ? END,
                worker_id = NULL, lease_expires_at = NULL,
                heartbeat_at = ?, updated_at = ?
            WHERE status = 'running' AND lease_expires_at IS NOT NULL
              AND lease_expires_at <= ?
        """), (now, now, now, now, now))
        return cur.rowcount


def mark_interrupted_jobs() -> int:
    """Deprecated compatibility shim: recover expired leases only."""
    return recover_expired_jobs()
