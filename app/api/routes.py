import os
import sys
import time
from contextlib import asynccontextmanager
from uuid import uuid4
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import FastAPI, HTTPException, Depends
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.api.security import require_api_key
from app.ingestion.clone import get_repo_name
from app.ingestion.embed_store import ingest_repo, list_ingested_repos, warmup
from app.agent.graph import agent_graph
from app import metrics
from app.persistence import job_store
from app.config import settings


@asynccontextmanager
async def lifespan(_app: FastAPI):
    job_store.init_db()
    try:
        elapsed = await run_in_threadpool(warmup)
        print(f"[startup] embedding models warm in {elapsed}s")
    except Exception as exc:
        print(f"[startup] warmup failed ({exc}); models will load lazily")
    yield


app = FastAPI(title="Agentic Codebase RAG Assistant",
              dependencies=[Depends(require_api_key)], lifespan=lifespan)


class IngestRequest(BaseModel):
    repo_url: str = Field(min_length=1, max_length=300)
    force: bool = False


class IngestResponse(BaseModel):
    repo_name: str
    chunks_stored: int


class IngestJobAccepted(BaseModel):
    job_id: str
    repo_name: str


class IngestJobStatus(BaseModel):
    job_id: str
    repo_name: str
    status: str
    stage: str
    chunks_stored: int | None = None
    elapsed_s: float = 0.0
    error: str | None = None


class RepoResponse(BaseModel):
    repo_name: str
    points: int


class ChatMessage(BaseModel):
    role: str = Field(min_length=1, max_length=20)
    content: str = Field(min_length=1, max_length=12_000)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=6_000)
    repo_name: str = Field(min_length=1, max_length=200)
    history: list[ChatMessage] = Field(default_factory=list, max_length=8)


class ChatResponse(BaseModel):
    answer: str
    source: str


class DebugChatResponse(BaseModel):
    route: str
    kb_grade: str | None = None
    web_grade: str | None = None
    answer: str
    source: str


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest):
    started = time.perf_counter()
    try:
        result = agent_graph.invoke({"question": req.question, "repo_name": req.repo_name,
                                     "history": [item.model_dump() for item in req.history]})
        metrics.record("chat_total", time.perf_counter() - started)
        return ChatResponse(answer=result["answer"], source=result["source"])
    except Exception as exc:
        metrics.record("chat_total", time.perf_counter() - started)
        metrics.record("chat_error", time.perf_counter() - started)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/chat/debug", response_model=DebugChatResponse)
def chat_debug(req: ChatRequest):
    started = time.perf_counter()
    try:
        result = agent_graph.invoke({"question": req.question, "repo_name": req.repo_name,
                                     "history": [item.model_dump() for item in req.history]})
        metrics.record("chat_total", time.perf_counter() - started)
        return DebugChatResponse(**{key: result.get(key) for key in DebugChatResponse.model_fields})
    except Exception as exc:
        metrics.record("chat_total", time.perf_counter() - started)
        metrics.record("chat_error", time.perf_counter() - started)
        raise HTTPException(status_code=500, detail=str(exc))


def _derive_repo_name(repo_url: str) -> str:
    if "://" in repo_url or repo_url.startswith("git@"):
        return get_repo_name(repo_url)
    return Path(repo_url).resolve().name


def validate_github_url(repo_url: str) -> None:
    from urllib.parse import urlparse
    try:
        parsed = urlparse(repo_url)
        custom_port = parsed.port is not None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid GitHub repository URL") from exc
    if (parsed.scheme != "https" or parsed.hostname != "github.com" or parsed.username
            or parsed.password or custom_port or parsed.query or parsed.fragment):
        raise HTTPException(status_code=400, detail="Use a plain HTTPS GitHub repository URL")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2 or not all(parts):
        raise HTTPException(status_code=400, detail="Expected https://github.com/owner/repository")


@app.post("/ingest", response_model=IngestResponse)
def ingest(req: IngestRequest):
    validate_github_url(req.repo_url)
    try:
        repo_name = _derive_repo_name(req.repo_url)
        count = ingest_repo(req.repo_url, force=req.force, repo_name=repo_name)
        return IngestResponse(repo_name=repo_name, chunks_stored=count)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/ingest/async", response_model=IngestJobAccepted, status_code=202)
def ingest_async(req: IngestRequest):
    """Persist a job; a separate worker process performs the ingestion."""
    validate_github_url(req.repo_url)
    try:
        repo_name = _derive_repo_name(req.repo_url)
        job_id = uuid4().hex
        job_store.create_job(job_id, repo_name, req.repo_url, req.force,
                             settings.ingest_max_attempts)
        return IngestJobAccepted(job_id=job_id, repo_name=repo_name)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Unable to queue ingestion job") from exc


@app.get("/ingest/status/{job_id}", response_model=IngestJobStatus)
def ingest_status(job_id: str):
    job = job_store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown ingest job")
    start = job.get("started_at") or job.get("created_at") or time.time()
    end = job.get("completed_at") or time.time()
    return IngestJobStatus(job_id=job["job_id"], repo_name=job["repo_name"],
                           status=job["status"], stage=job["stage"],
                           chunks_stored=job["chunks_stored"],
                           elapsed_s=round(end - start, 1), error=job["error"])


@app.get("/metrics")
def get_metrics():
    return {"latency": metrics.get_all_percentiles()}


@app.post("/metrics/reset")
def reset_metrics():
    metrics.reset()
    return {"status": "cleared"}


@app.get("/repos", response_model=list[RepoResponse])
def repos():
    try:
        return [RepoResponse(**item) for item in list_ingested_repos()]
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
