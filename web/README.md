# CodeSage Web

The Next.js App Router frontend and server-side FastAPI proxy for CodeSage.

## Product access model

The core experience is public and does not require visitor accounts or login. Visitors can submit public GitHub repository URLs and chat with indexed public repositories.

The FastAPI API key is an internal service-to-service credential, not a user login. Keep the backend private and let the Next.js server-side BFF attach `CODESAGE_API_KEY`. Never expose this value through a `NEXT_PUBLIC_` variable or browser response.

## Local setup

1. Copy `.env.example` to `.env.local`.
2. Set `CODESAGE_API_BASE_URL` to the backend URL.
3. Set `CODESAGE_API_KEY` to the same server-side key configured on FastAPI.
4. Set `CODESAGE_BFF_ENABLED=true` to enable the frontend proxy.
5. Set `CODESAGE_ENABLE_INGESTION=true` when public-repository ingestion is enabled.
6. Start the frontend with `npm run dev`.

The example environment keeps both gates disabled for safe local setup. For a public deployment, enable the BFF and ingestion only after the backend is private and the frontend/edge deployment has request-rate limits configured.

## Public-service safeguards

- FastAPI bounds chat question length, history size, message length, and repository URL length.
- Async ingestion has a configurable process-local concurrency cap via `MAX_CONCURRENT_INGEST_JOBS` (default: 2).
- The API accepts HTTPS GitHub repository URLs only.
- The backend API key remains server-side and is not a visitor credential.

The ingestion semaphore is process-local and assumes the current single-worker backend deployment. If the backend is scaled to multiple workers or instances, enforce a shared queue/concurrency limit and rate limits at the edge. Configure edge rate limits for chat and ingestion before opening the service to the public; in-process limits alone are not a distributed abuse-control system.

## Commands

- `npm run dev` — start the development server.
- `npm run typecheck` — run the TypeScript checker.
- `npm run lint` — run ESLint.
- `npm run test` — run frontend tests.
- `npm run build` — create a production build.
