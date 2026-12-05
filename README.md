<div align="center">

# CodeSage — Agentic Codebase Assistant

**Ask questions about public GitHub repositories. Explore architecture, trace implementation, and get evidence-backed answers.**

[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Next.js](https://img.shields.io/badge/Web-Next.js_16-black?logo=next.js)](https://nextjs.org/)
[![LangGraph](https://img.shields.io/badge/Orchestration-LangGraph-1C3C3C)](https://langchain-ai.github.io/langgraph/)
[![Qdrant](https://img.shields.io/badge/Vector_DB-Qdrant-DC244C)](https://qdrant.tech/)

</div>

---

## What is CodeSage?

CodeSage is a repository-aware AI assistant. Give it a public GitHub repository URL, let it index the codebase, and ask questions in natural language.

It is designed for questions such as:

- What does this project do, and how is it structured?
- Where is a particular API or feature implemented?
- How do two modules interact?
- What happens when a request enters the application?
- Which files should I inspect to understand a particular workflow?

The assistant retrieves code chunks and repository-level structural context before generating an answer. The agent workflow can route questions to codebase retrieval, web search, or a direct response, and can assess whether the available evidence is sufficient.

**Product scope:** public GitHub repositories, with no mandatory visitor account or login for the core experience. A global repository catalogue, private repositories, user workspaces, and RBAC are intentionally out of scope for the current version.

## Architecture

<p align="center">
  <img src="assets/architecture.png" alt="CodeSage system architecture" width="100%">
</p>

### Ingestion and retrieval

1. Validate a public HTTPS GitHub repository URL.
2. Clone the repository into a temporary workspace and identify its commit revision. The workspace is deleted after ingestion.
3. Parse supported source files with Tree-sitter and create AST-aware chunks.
4. Generate dense embeddings with Gemini and lexical sparse vectors.
5. Store vectors, source metadata, and repository manifest data in Qdrant.
6. Retrieve relevant chunks with hybrid dense/sparse search and pass bounded context to the agent.

Repository generations are staged before their manifest is published, so an incomplete re-index does not become the active generation.

### Agent workflow

<p align="center">
  <img src="assets/Agent Decision and Self-Correction Flow.png" alt="CodeSage agent decision and self-correction workflow" width="100%">
</p>

The workflow routes a question, retrieves evidence when appropriate, grades retrieved context, and generates a grounded response or an insufficient-evidence fallback. Web search is available for questions that require external information.

## Technology stack

| Layer | Technology | Responsibility |
|---|---|---|
| Frontend | Next.js 16, React 19, TypeScript | Public chat experience and repository workflow |
| UI data layer | Redux Toolkit, RTK Query | Client-side API state |
| Backend | FastAPI, Pydantic | Chat, ingestion, status, and metrics endpoints |
| Agent orchestration | LangGraph | Routing, retrieval, grading, and answer generation |
| Code understanding | Tree-sitter | AST-aware parsing and chunking |
| Dense embeddings | Gemini `gemini-embedding-001` | Semantic code and query vectors |
| Sparse retrieval | Hashed lexical vectors + Qdrant IDF | Exact-term/code-symbol matching |
| Vector database | Qdrant | Hybrid retrieval and repository metadata |
| LLM providers | Groq, OpenRouter | Agent response generation and fallback |
| Web search | Tavily, DuckDuckGo | External evidence when needed |
| Job persistence | PostgreSQL (`DATABASE_URL`) / SQLite fallback | Durable hosted job records; local SQLite development |
| Testing | Pytest, Vitest, Testing Library | Backend and frontend validation |

## Project structure

```text
CodeSage/
├── app/
│   ├── agent/                 # LangGraph workflow and agent nodes
│   ├── api/                   # FastAPI routes and service-key validation
│   ├── ingestion/             # Clone, Tree-sitter, chunking, embeddings, Qdrant
│   ├── persistence/           # PostgreSQL/SQLite queue, leases, retries
│   ├── worker.py              # Standalone ingestion worker process
│   └── config.py
├── web/                       # Next.js App Router frontend and BFF
├── tests/                     # Backend tests
├── eval/                      # Evaluation and latency tools
├── assets/                    # Architecture and workflow diagrams
├── Dockerfile                 # FastAPI backend image
├── docker-compose.yml         # Local Qdrant service
└── docker-compose.prod.yml    # PostgreSQL + Qdrant + API + worker
```

## Local development

### Prerequisites

- Python 3.13
- Node.js version supported by the installed Next.js release
- Docker Desktop / Docker Engine
- Gemini API key for embeddings
- At least one configured LLM provider key (Groq or OpenRouter)

### 1. Clone and configure

```bash
git clone https://github.com/muralikrishna1729/CodeSage.git
cd CodeSage
cp .env.example .env
```

Add provider keys to `.env`. Generate an internal backend service key:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Set the result as `CODESAGE_API_KEY`. This is a server-to-server credential between the Next.js BFF and FastAPI; it is not a visitor login or account credential.

### 2. Start Qdrant

```bash
docker compose up -d
```

The local Compose file maps Qdrant's container port 6333 to host port 6335. Keep `QDRANT_HOST=localhost` and set `QDRANT_PORT=6335` in `.env`.

### 3. Install Python dependencies and start FastAPI

Use Python 3.13 for the pinned Tree-sitter dependency combination.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
uvicorn app.api.routes:app --reload --port 8010
```

The backend requires the `CODESAGE_API_KEY` header on API requests. The Next.js BFF adds it server-side.

### 4. Start the Next.js frontend

In another terminal:

```powershell
cd web
npm install
Copy-Item .env.example .env.local
```

Set these values in `web/.env.local`:

```dotenv
CODESAGE_API_BASE_URL=http://localhost:8010
CODESAGE_API_KEY=the_same_generated_backend_service_key
CODESAGE_BFF_ENABLED=true
CODESAGE_ENABLE_INGESTION=true
```

Then run:

```powershell
npm run dev
```

Open **http://localhost:3000**.

## API overview

| Endpoint | Purpose |
|---|---|
| `POST /ingest/async` | Start public GitHub repository ingestion |
| `GET /ingest/status/{job_id}` | Read ingestion progress |
| `POST /chat` | Ask a question about an indexed repository |
| `POST /chat/debug` | Chat with routing and evidence diagnostics |
| `GET /repos` | List indexed repositories |
| `GET /metrics` | Read pipeline latency percentiles |
| `POST /metrics/reset` | Reset latency samples |

Interactive API documentation is available at **http://localhost:8010/docs** during local development. The backend endpoints require the internal `X-API-Key` header.

## Public access and service protection

Visitors do not need to register or supply provider credentials. The service keeps its provider keys and backend service key on the server.

Current safeguards include:

- HTTPS GitHub repository URL validation.
- Bounded repository URL, chat question, message, and history sizes.
- Configurable concurrent async-ingestion limit (`MAX_CONCURRENT_INGEST_JOBS`, default 2).
- A server-side BFF that does not forward backend error bodies or expose the service key.
- Separate feature gates for the BFF and ingestion.

The ingestion semaphore is process-local and assumes a single backend worker. Before public launch, configure edge rate limits for chat and ingestion, keep FastAPI and Qdrant private, and use a shared queue/concurrency mechanism if the backend is scaled across workers or instances. The in-process semaphore alone is not a distributed rate limiter.

### Production launch checklist

- [x] Pin the Qdrant container version used by both local and production Compose files (`qdrant/qdrant:v1.20.3`).
- [ ] Configure edge-level rate limits on the public Next.js BFF routes for chat and ingestion. Apply separate policies so expensive ingestion requests cannot exhaust chat capacity; choose thresholds based on expected traffic and provider quotas.
- [ ] Protect the FastAPI service with the server-to-server API key. On the selected free Vercel + Render topology, the BFF uses public HTTPS; private networking is not available.
- [ ] Keep Qdrant's REST and gRPC ports private; do not publish them to the public internet.
- [ ] Keep `CODESAGE_API_KEY` in server-only environment configuration. Never use a `NEXT_PUBLIC_` variable for it.
- [ ] Keep `CODESAGE_BFF_ENABLED` and `CODESAGE_ENABLE_INGESTION` disabled until the private backend path and edge rate limits have been tested.
- [ ] Verify the deployment platform's forwarded client-IP behavior before configuring IP-based rate limits. Do not trust arbitrary client-supplied forwarding headers.
- [x] Use the PostgreSQL-backed worker queue for multi-process ingestion; configure worker concurrency and monitor queue depth and expired leases.
- [ ] Run a deployment smoke test: health/readiness, repository ingestion, ingestion status polling, chat, and expected 429 behavior under a controlled rate-limit test.

The repository does not prescribe a specific edge provider. Implement the rate-limit policies in the selected hosting platform or trusted reverse proxy, then record the actual policy and thresholds in the deployment runbook.

### Ingestion persistence status

- `DATABASE_URL` selects PostgreSQL through psycopg; legacy `postgres://` URLs are normalized to `postgresql://`.
- If `DATABASE_URL` is unset, the existing SQLite store and `JOB_DB_PATH` behavior remain available for local development.
- Hosted GitHub clones are created under a per-ingestion temporary directory and removed on success, skip, or failure. Qdrant remains the durable store for indexed code chunks and repository manifests.
- **Not yet restart-safe:** the async ingestion worker still runs in a daemon thread inside the API process. Job records survive when PostgreSQL is configured, but in-flight work is marked interrupted after a backend restart.

## Deployment target: Vercel + Render + Qdrant Cloud

The selected deployment direction for the portfolio/demo environment is:

| Component | Target | Deployment boundary |
|---|---|---|
| Next.js 16 frontend and BFF | Vercel | Server-side Route Handlers; never expose backend/provider secrets to browser code |
| FastAPI backend | Render Web Service | Public HTTPS endpoint for the free-demo topology; require the existing `X-API-Key` on every backend API request |
| Vector database | Qdrant Cloud | Managed cluster; connect from FastAPI using the cluster URL, API key, and TLS |

This is a demo-first topology, not a claim of private Vercel-to-Render networking. Vercel and Render are separate providers, so the Vercel BFF reaches a Render free web service over HTTPS. Keep the backend service key strong, server-only, rotated if exposed, and required by every API route. Add independent edge rate limits to the public BFF chat and ingestion routes before enabling public traffic.

### Free-tier constraints that affect readiness

- Vercel Hobby is limited to personal, non-commercial use. Confirm that this fits the intended use before choosing it.
- Render Free web services sleep after 15 minutes without inbound traffic, have ephemeral filesystems, and cannot receive private-network traffic. A cold start can take about a minute.
- Hosted ingestion job records use PostgreSQL when `DATABASE_URL` is configured; SQLite remains the local-development fallback. Set `DATABASE_URL` to a managed PostgreSQL connection string (for example, Neon) on Render. Remote Git clones now use disposable temporary workspaces and are deleted after ingestion; indexed chunks and repository manifests remain in Qdrant. No clone object-storage bucket is required for the current ingestion flow.
- The current ingestion executor is still a process-local daemon thread. PostgreSQL preserves job records, but a Render restart can interrupt an active job; the startup recovery currently marks it as interrupted rather than resuming it. Do not describe this as a durable queue until the separate worker/queue milestone is implemented.
- Qdrant Cloud Free is for prototypes and testing: one node, 1 GB RAM, 4 GB disk, no uptime SLA, and automatic suspension/deletion after extended inactivity. It is suitable for a small demo dataset, not a production availability commitment.

### Deployment sequence

1. Validate the Vercel build and preview deployment for the existing `web/` Next.js application.
2. Configure managed PostgreSQL and `DATABASE_URL` for durable job records. Remote source clones are temporary; separately decide whether to add a durable worker service before enabling public ingestion.
3. Create a Qdrant Cloud cluster and configure its endpoint, API key, and TLS settings as server-side Render environment variables.
4. Configure Vercel's server-only `CODESAGE_API_BASE_URL` and `CODESAGE_API_KEY`; keep BFF and ingestion gates disabled until backend authentication, storage, and rate limits are verified.
5. Run deployment smoke tests for health/readiness, ingestion, status polling, chat, and rate-limit responses.

The root Dockerfile builds the FastAPI backend. `docker-compose.prod.yml` is for self-hosted deployment and runs Qdrant plus FastAPI; it is not the Vercel/Render/Qdrant Cloud deployment mechanism. Do not expose Qdrant ports publicly.

Do not deploy the Next.js app as a static-only site: its Route Handlers are required for the server-side API proxy.

## Validation commands

Backend:

```bash
python -m pytest
docker build -t codesage-backend .
```

Frontend (from `web/`):

```bash
npm run test
npm run typecheck
npm run lint
npm run build
```

Run these checks against the deployment branch before merging or enabling public ingestion.

---

## Current project focus

Make the core loop dependable: **paste a public GitHub URL → index the repository → ask useful questions → receive evidence-backed answers.**

Features that do not improve that loop are deliberately deferred.
