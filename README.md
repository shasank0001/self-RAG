# Self-RAG Knowledge Chat

> A company knowledge app where colleagues share document collections called **Bins**, control access by workspace, person, department, or project, and ask questions with source citations through a Self-RAG pipeline. Existing personal collections stay private.

**Implemented:** company workspaces, roles, invitations, shared/restricted bins, document downloads, and access-aware chat. **Next:** document versions/replacement, source previews, individual document deletion, connectors, and SSO.

Company workflow, access policy, edge cases and the implementation roadmap: [Company collaboration](docs/company_collaboration.md).

## Table of Contents

1. [What This Is](#1-what-this-is)
2. [Features](#2-features)
3. [Architecture](#3-architecture)
4. [Tech Stack](#4-tech-stack)
5. [Repository Structure](#5-repository-structure)
6. [Prerequisites](#6-prerequisites)
7. [Quick Start](#7-quick-start)
8. [Backend / Frontend Setup (manual)](#8-backend--frontend-setup-manual)
9. [Clerk Auth + Webhook Setup](#9-clerk-auth--webhook-setup)
10. [API Reference](#10-api-reference)
11. [Self-RAG Pipeline](#11-self-rag-pipeline)
12. [Ingestion Pipeline](#12-ingestion-pipeline)
13. [Frontend Routes](#13-frontend-routes)
14. [Streaming (SSE) Notes](#14-streaming-sse-notes)
15. [Observability and Hardening](#15-observability-and-hardening)
16. [Testing](#16-testing)
17. [Deployment Notes](#17-deployment-notes)
18. [References](#18-references)

---

## 1. What This Is

Users create knowledge collections called **Bins**, either in Personal or a company workspace. Company bins can be private, company-wide, or restricted; membership and bin permissions apply to retrieval, downloads, saved answers, and SSE replay. Each bin holds uploaded files (PDF, `.txt`, `.docx`) and pasted text. During chat, the user selects one or more bins. A LangGraph Self-RAG pipeline decides whether to retrieve, fetches relevant chunks from the selected bins' Pinecone namespaces, grades relevance, rewrites weak queries, generates a grounded answer with citations, and checks for hallucinations before responding.

If no bins are selected — or the decision node returns `skip` — the system answers from parametric LLM knowledge and labels it **Parametric** in the UI. Grounded answers are labelled **Grounded** with expandable citations.

Goals: fine-grained control over what knowledge the AI draws from; folder-like bin UX; honesty (every answer is grounded or explicitly labelled parametric); provider swaps via config, not code rewrites.

---

## 2. Features

- **Auth (Clerk only):** hosted sign-in/sign-up, backend validates Clerk JWTs per request, `users` mirrored via idempotent Svix webhooks (`user.created/updated/deleted`). See [§9](#9-clerk-auth--webhook-setup).
- **Workspaces:** create a company, invite verified colleagues with expiring copyable links, manage owner/admin/editor/viewer roles, departments/projects and audit activity. Switch between Personal and companies from the top bar.
- **Bins:** create, search/filter/page through accessible collections, manage sharing and transfer ownership. Whole-bin deletion through the API purges the namespace and stored files before SQL deletion.
- **Content:** PDF/TXT/DOCX batch uploads, persistent document status (`queued`, `running`, `succeeded`, `failed`), contributor attribution and authenticated downloads. Pasted text is supported through the API. Stable versions and individual document deletion are planned in the next lifecycle increment.
- **Chat:** new session, multi-select bin picker, change bins mid-session (effective next message, persisted), live token streaming, `Grounded` vs `Parametric` badges, citation panel with source excerpts, thinking-step visibility while the graph runs.
- **History:** auto-saved sessions, chronological list, read-only detail at `/history/:sessionId`, editable resume at `/chat/:sessionId`, session delete (messages only, bins untouched).
- **Resumable streams:** SSE cursor (`assistant_message_id:sequence_number`) + `Last-Event-ID` support; see `docs/phase5_sse_contract.md`.

### Who can access company documents?

| Bin visibility | Who can read | Who can contribute |
| --- | --- | --- |
| Private | Active bin owner only | Owner, if their workspace role allows editing |
| Company | All active company members | Workspace editors, admins, and owners |
| Restricted | Owner, granted people/groups, and company admins/owners | Eligible editors with a contribution grant, the owner, and admins/owners |

Workspace viewers remain read-only even if a bin or group grant says editor. Administrators manage non-private bins; their role does not grant access to private content. Conversations remain private to their author. Membership removal takes effect through database checks even while an old identity token remains valid.

---

## 3. Architecture

```text
React (Vite, TS) frontend
  │  authenticated REST + streaming POST (fetch + ReadableStream)
  ▼
FastAPI backend (/api/v1)
  │  Clerk JWT auth → SQLAlchemy 2 (async) + Postgres (app state)
  │  LangGraph Self-RAG orchestration (retrieve → grade → rewrite → generate → verify)
  │  Embedding + LLM provider routing (OpenRouter default, Pinecone, Ollama fallback)
  ▼
Pinecone vector store (one namespace per bin)
```

Key decisions:

- **One Pinecone namespace per bin** (opaque server-generated namespace). Multi-bin retrieval queries selected namespaces and merges results; bin delete purges the namespace.
- **Async ingestion:** upload returns immediately with queued status; a worker does parse → chunk → embed → upsert and updates status. Frontend polls until terminal.
- **Streaming over POST:** `POST /api/v1/chat/sessions/{session_id}/message` streams SSE frames (`thinking`, `token`, `citations`, `done`, `error`) so the `Authorization` header can be sent (native `EventSource` is GET-only).
- **Clerk owns auth:** backend stores no passwords; `get_or_create_user_from_claims` lazily provisions local users so first-login requests never hit FK violations.

---

## 4. Tech Stack

| Layer        | Technology | Notes |
|---|---|---|
| Frontend     | React 19 + TypeScript, Vite, Tailwind v4 | `pnpm`, TanStack Query (server state), Zustand (ephemeral UI), Clerk React SDK |
| Backend      | FastAPI, SQLAlchemy 2 (async) + asyncpg, Alembic, Pydantic v2 | `uv`, structured JSON logging, OpenTelemetry optional, Prometheus `/metrics` |
| Vector store | Pinecone (namespace per bin) | host- or index-name-based connection |
| Orchestration| LangGraph (`StateGraph` + conditional edges) | versioned prompt templates under `backend/app/pipeline/prompts/` |
| Embeddings (current default) | OpenRouter `openai/text-embedding-3-small`, 1536-dim | re-ingest required on model/provider change |
| Generation   | OpenRouter (OpenAI-compatible) + fallbacks | heartbeat + retry envs, see [§14](#14-streaming-sse-notes) |
| Auth         | Clerk (JWT + Svix webhooks) | JWKS-verified, raw-body signature check, `svix-id` dedupe |
| Infra        | Docker Compose (Postgres 17 + backend), Grafana/Prometheus assets, `ops/` runbooks | `infra/docker/backend.Dockerfile` |

---

## 5. Repository Structure

```text
.
├── backend/
│   ├── app/
│   │   ├── api/v1/routes/   # auth, bins, chat, health, ingestion, messages,
│   │   │                   # observability, sessions, webhooks, workspaces, documents
│   │   ├── auth/            # Clerk JWT verification (JWKS)
│   │   ├── core/            # config, errors, logging, tracing, pipeline_config
│   │   ├── db/              # engine/session, base models
│   │   ├── models/          # users, workspaces/members/groups/grants, bins, items,
│   │   │                   # sessions, messages, jobs, telemetry
│   │   ├── pipeline/        # graph, state, nodes/*, prompts/*, evals/
│   │   ├── router/          # llm_router, embedding_router
│   │   ├── services/        # chat, ingestion/*, authorization, webhooks, usage
│   │   └── main.py
│   ├── alembic/             # migrations + versions/
│   ├── config.yaml          # pipeline/provider routing
│   ├── scripts/             # seed_phase1.py, check_db.py, run_phase4_evals.py
│   └── tests/               # phase-organised suites + evals
├── frontend/
│   └── src/
│       ├── pages/           # BinList, Chat, History, Settings, Invite, SignIn, SignUp
│       ├── components/      # BinPicker, CitationPanel, MessageContent,
│       │                   # RetrievalModeBadge, ThinkingPanel
│       ├── hooks/           # useChat, useSSE
│       ├── lib/             # api/client, auth, stream/sse
│       ├── store/chatStore.ts
│       └── routes.tsx
├── docs/                    # phase5_sse_contract.md, pipeline_change_summary.md,
│                            # runbooks/*, perf/*
├── infra/docker/            # backend.Dockerfile
├── ops/                     # db backup/restore, monitoring, policies
├── tests/perf/k6/           # chat + ingestion load scripts
├── project_overview.md      # full product spec
└── docker-compose.yml
```

Planning docs (`plan.md`, `phase*_plan.md`) are intentionally gitignored (`**/*_plan.md`); `project_overview.md` is the tracked spec.

---

## 6. Prerequisites

- Python 3.12+
- `uv`
- Node.js 20.19+ (or 22.12+)
- npm (bundled with Node.js); pnpm is optional
- Docker + Docker Compose

## Frontend Standards

- Every frontend task must use the frontend design skill (`frontend-design`) during implementation.
- For chat UI work, use `reference_images/chat_interface.png` as the visual reference baseline for layout, composition, and interaction density.
- Use `web-design-reviewer` for visual QA/review passes when UI changes are substantial.
- UI direction should stay clean, simple, and minimal.
- Prefer clear hierarchy, generous spacing, restrained color usage, and low visual noise over decorative styling.
- Keep responsive behavior predictable on desktop and mobile.

---

## 7. Quick Start

1. Copy environment files:

```bash
cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env.local
```

2. Start Postgres:

```bash
docker compose up -d postgres
```

If port `5432` is already in use:

```bash
POSTGRES_PORT=5433 docker compose up -d postgres
```

3. Install dependencies:

```bash
make setup
```

4. Run migrations:

```bash
make db-upgrade
```

Alternate port example:

```bash
ALEMBIC_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5433/selfrag \
DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5433/selfrag \
make db-upgrade
```

5. Configure the Clerk keys/issuer and Pinecone/OpenRouter credentials in the copied environment files (see [§9](#9-clerk-auth--webhook-setup) and `backend/.env.example`). Restart the backend after changing its environment.

6. Start the backend and frontend in separate terminals:

```bash
# Terminal 1, repository root
make dev-backend
```

```bash
# Terminal 2, repository root
make dev-frontend
```

Open the Vite URL shown in the frontend terminal, usually `http://localhost:5173`.

### Company setup

Sign in → Settings → Create workspace → People → create and copy an invitation link → create a bin → choose its visibility → upload documents → wait for successful ingestion → Chat. Invitations require `CLERK_SECRET_KEY` on the server to verify the recipient email; this release does not send email.

The workspace picker scopes list/create calls through `X-Workspace-ID`; omitting the header selects Personal. The server independently checks stored membership and resource permissions for every operation. Conversations remain private to their author. Offboarding ends company access and removes direct/group grants without deleting shared work. Private bins need explicit transfer by their current manager before offboarding; administrators cannot read private bins.

---

## 8. Backend / Frontend Setup (manual)

```bash
cd backend
uv venv
uv sync
cp .env.example .env
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

```bash
cd frontend
pnpm install
cp .env.example .env.local
pnpm dev
```

If pnpm is unavailable, use `npm ci` and `npm run dev` in `frontend/`. The root Makefile also supports npm.

---

## 9. Clerk Auth + Webhook Setup

1. In Clerk Dashboard, create an application and collect publishable key (`pk_...`), secret key (`sk_...`), and issuer URL for `CLERK_ISSUER`.
2. Backend env (`backend/.env`): `CLERK_ISSUER`, `CLERK_JWKS_URL` (optional, derived from issuer when omitted), `CLERK_AUDIENCE` (optional), `CLERK_SECRET_KEY`, `CLERK_PUBLISHABLE_KEY`.
3. Frontend env (`frontend/.env.local`): `VITE_CLERK_PUBLISHABLE_KEY`.
4. Protected API routes require `Authorization: Bearer <clerk_session_token>`.
5. Restart the backend after changing Clerk env vars.

Webhooks (Svix):

1. Expose the backend (e.g. `cloudflared tunnel --url http://localhost:8000`).
2. Add Clerk webhook endpoint `<your-public-url>/webhooks/clerk`.
3. Set `CLERK_WEBHOOK_SECRET` (`whsec_...`) in `backend/.env`.
4. Events `user.created/updated/deleted` are processed idempotently: signature verification uses raw request bytes + `svix-id`/`svix-timestamp`/`svix-signature`, and duplicate deliveries (same `svix-id`) are ignored.

---

## 10. API Reference

All `/api/v1/*` routes (except health/readiness and `/webhooks/clerk`) require `Authorization: Bearer <Clerk JWT>`. Webhooks mount at the root: `POST /webhooks/clerk`.

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/v1/health`, `/api/v1/ready` | Liveness / readiness (DB check) |
| `GET` | `/metrics` | Prometheus metrics |
| `GET` | `/api/v1/auth/me` | Current user identity |
| `POST` | `/webhooks/clerk` | Clerk lifecycle events (Svix-verified) |
| `GET`/`POST` | `/api/v1/bins` | List / create bins |
| `GET`/`DELETE` | `/api/v1/bins/{bin_id}` | Bin detail + capabilities / delete (DB + namespace purge) |
| `POST` | `/api/v1/bins/{bin_id}/items/upload` | File upload, queues ingestion |
| `POST` | `/api/v1/bins/{bin_id}/items/text` | Pasted text, queues ingestion |
| `GET` | `/api/v1/bins/{bin_id}/items/{item_id}/ingestion-status` | Item ingest status |
| `GET` | `/api/v1/ingestion/jobs/{job_id}` | Job status |
| `GET` | `/api/v1/ingestion/failures`, `/api/v1/ingestion/metrics` | Accessible failures / operator-only counters |
| `GET`/`POST` | `/api/v1/sessions` | List / create chat sessions |
| `GET`/`DELETE` | `/api/v1/sessions/{session_id}` | Session detail / delete |
| `PATCH` | `/api/v1/sessions/{session_id}/bins` | Update active bins (`last_active_bin_ids`) |
| `GET` | `/api/v1/sessions/{session_id}/messages` | Session messages |
| `POST` | `/api/v1/chat/sessions/{session_id}/message` | Chat turn, SSE stream (new or `cursor` resume) |
| `GET` | `/api/v1/observability/usage-rollups` | Operator-only global usage aggregates |
| `GET`/`POST` | `/api/v1/workspaces` | List memberships / create company |
| `PATCH` | `/api/v1/workspaces/{id}` | Rename company |
| `GET` | `/api/v1/workspaces/{id}/members` | List members |
| `PATCH`/`DELETE` | `/api/v1/workspaces/{id}/members/{member_id}` | Change role / remove member |
| `GET`/`POST` | `/api/v1/workspaces/{id}/invitations` | List invitations / create link |
| `DELETE` | `/api/v1/workspaces/{id}/invitations/{invitation_id}` | Revoke invitation |
| `POST` | `/api/v1/workspaces/invitations/inspect`, `/api/v1/workspaces/invitations/accept` | Verify invited email / join workspace |
| `GET`/`POST` | `/api/v1/workspaces/{id}/groups` | List / create departments or projects |
| `PUT`/`DELETE` | `/api/v1/workspaces/{id}/groups/{group_id}` | Update / delete department or project |
| `GET` | `/api/v1/workspaces/{id}/activity` | Owner/admin audit log |
| `GET`/`PUT` | `/api/v1/bins/{id}/access` | Read sharing policy / save with original revision |
| `PUT` | `/api/v1/bins/{id}/ownership` | Explicit ownership transfer |
| `GET` | `/api/v1/bins/{id}/documents` | List documents with ingestion status |
| `GET` | `/api/v1/bins/{id}/documents/{item_id}/download` | Authenticated original download |

---

## 11. Self-RAG Pipeline

LangGraph `StateGraph` over a typed state (message, session/user/bin IDs, rewritten query, retrieved chunks, citations, `retrieval_mode`, attempt counters, final answer).

```text
message + bin_ids → retrieval decision (retrieve | skip; bypass if no bins)
  retrieve → multi-bin Pinecone retrieval (parallel per-namespace)
           → relevance grader (per-chunk yes/no)
             weak set → query rewriter + re-retrieve (bounded attempts)
           → answer generator (grounded prompt + citations, or parametric prompt)
  skip ──────────────→ answer generator (empty docs, parametric mode)
           → hallucination grader (grounded answers only)
             not grounded → regenerate with corrective feedback (bounded retries)
           → final response + citations
```

- **No-bin / skip fallback:** decision node bypassed or `skip` → generator runs with empty docs → stored and displayed as `parametric` with empty citations.
- **Bounded loops:** rewrite and regeneration retries both have configured ceilings — requests finish or return a structured error.
- **Prompts are versioned:** `backend/app/pipeline/prompts/templates/<node>/v1.txt` via a prompt registry; evals pin prompt versions per case.
- **Routing/fallbacks:** `backend/config.yaml` + `LLMRouter`/`EmbeddingRouter`; provider failures fall back along the configured chain (fail-fast on auth/config errors, retry on transient 429/5xx).

---

## 12. Ingestion Pipeline

1. **Parse** — PDF via PyMuPDF, DOCX paragraph text, TXT passthrough; whitespace normalisation; unsupported types rejected.
2. **Chunk** — recursive character splitter with overlap; deterministic chunk IDs (`{item_id}:{chunk_index}` + content hash) so re-ingest is stable.
3. **Embed** — active `EmbeddingRouter` provider (same model family used for query embeddings at retrieval).
4. **Upsert** — into the bin's Pinecone namespace with source text and `{item_id, bin_id, source_name, source_type, chunk_index, chunk_id, content_hash}` metadata (batched, within provider payload limits).
5. **Status** — `queued → running → succeeded` (or `failed` with a user-safe message; full tracebacks stay server-side). Frontend polls status endpoints until terminal.

Whole-bin deletion purges the namespace and files. Individual document deletion will be added with document/version citation provenance; it is not exposed by the current API. Changing the embedding model/provider requires re-ingesting affected bins (stored dimensions must stay aligned) — see `backend/config.yaml`.

---

## 13. Frontend Routes

Actual routes (`frontend/src/routes.tsx`; `/` requires auth):

| Route | Page | Notes |
|---|---|---|
| `/` | Bins list (`BinListPage`) | index route, bin cards |
| `/chat` | New chat (`ChatPage`) | bin picker sidebar |
| `/chat/:sessionId` | Resume (editable) | restores last active bins |
| `/history` | History list (`HistoryPage`) | chronological sessions |
| `/history/:sessionId` | History detail (read-only) | no composer; "continue in chat" link |
| `/settings` | Company settings | workspace, people, departments/projects, activity |
| `/invite#token=…` | Invitation review | verified matching account required; explicit acceptance |
| `/sign-in`, `/sign-up` | Clerk hosted | public |

Data flow: TanStack Query owns server state (bins, documents, sessions, messages, ingestion polling). Each account/workspace has a separate query cache. Switching workspace aborts requests and resets the active chat. Zustand holds transient stream state; composer drafts and bin selections use component state.

---

## 14. Streaming (SSE) Notes

- Streaming endpoint: `POST /api/v1/chat/sessions/{session_id}/message`
- Full wire contract: `docs/phase5_sse_contract.md` (event envelope, `thinking`/`token`/`citations`/`done`/`error`, cursor resume, `Last-Event-ID`).
- New stream: send `{message, bin_ids?}`. Resume: send `{cursor}` (`assistant_message_id:sequence_number`).
- Backend stream env: `CHAT_STREAM_HEARTBEAT_INTERVAL_MS=10000`
- Frontend retry env: `CHAT_STREAM_RETRY_MAX_ATTEMPTS=5`, `CHAT_STREAM_RETRY_BASE_MS=500`

---

## 15. Observability and Hardening

- Structured JSON logging with correlation context (`request_id`, `chat_id`, `job_id`, `bin_id`, `provider`, `model`, `fallback_attempt`).
- OpenTelemetry: `OTEL_TRACING_ENABLED=true`, `OTEL_EXPORTER_OTLP_ENDPOINT=<collector-url>`, `OTEL_SERVICE_NAME=self-rag-backend`.
- Prometheus: `GET /metrics`; alerts in `ops/monitoring/prometheus/alerts_phase6.yml`; dashboard in `ops/monitoring/grafana/`.
- Usage: `GET /api/v1/observability/usage-rollups` and ingestion metrics require a Clerk user ID in `OPERATOR_CLERK_USER_IDS` (empty denies access). Protect `/metrics` at the operational network boundary.
- Rate limiting + request-size protections on by default. Never log secrets, JWTs, or raw file bytes. Runbooks: `docs/runbooks/` (backup/restore drill, migration safety, release checklist, security ops, SLO/alerts).

---

## 16. Testing

```bash
make test            # backend suite
cd frontend && npm test && npm run build
```

Backend suites under `backend/tests/` (phase-organised: auth/webhooks, ingestion, RAG pipeline, router, prompts, sessions/history, streaming, observability, security, vector index) plus eval harness (`backend/scripts/run_phase4_evals.py`, golden dataset in `backend/tests/evals/`). Load scripts: `tests/perf/k6/`. Seed/verify: `uv run python scripts/seed_phase1.py`, `uv run python scripts/check_db.py`.

Database regressions require an isolated Postgres database migrated to head. Set `TEST_DATABASE_URL` to its `postgresql+asyncpg://…` URL before `make test`; otherwise those tests are skipped. CI supplies this database. The latest local validation passed 148 backend tests and 16 frontend tests, plus the production frontend build; live Clerk/Pinecone/LLM acceptance remains a pilot deployment check.

Migrations:

```bash
make db-revision m="describe change"
make db-upgrade
make db-downgrade
```

---

## 17. Deployment Notes

- Order: Configure database, identity, and provider credentials → migrate Postgres → deploy backend → deploy frontend → verify a pilot workspace.
- Compose: `docker compose up -d postgres` starts the database. `docker compose --profile dev up -d --build backend` starts the development backend after replacing placeholder credentials. The backend image builds from `infra/docker/backend.Dockerfile`; Ollama requires a separately managed instance.
- Embedding swap = new index dims + offline re-ingest; never mix dimensions in one index.
- Uploaded bytes live outside git (`data/` is gitignored); back up Postgres (`ops/db/backup.sh`) and the uploads volume.
- Company migration `20261024_0006` leaves existing personal bins and conversations private. Its downgrade removes workspace/sharing metadata; use a backup and reviewed restore plan for an active company.
- Keep webhook endpoint public + Svix-verified; all `/api/v1/*` app routes JWT-protected.

---

## 18. References

- Full product spec: `project_overview.md`
- Streaming contract: `docs/phase5_sse_contract.md`
- Pipeline changes: `docs/pipeline_change_summary.md`
- Runbooks: `docs/runbooks/`
- Self-RAG paper (Asai et al., 2023): https://arxiv.org/abs/2310.11511
- LangGraph: https://langchain-ai.github.io/langgraph/
- Pinecone namespaces: https://docs.pinecone.io/guides/indexes/use-namespaces
- Clerk JWT handling: https://clerk.com/docs/backend-requests/handling/manual-jwt
- Clerk webhooks: https://clerk.com/docs/webhooks/overview

See [review fixes and reindexing](docs/review_fixes.md) for the October 2026 fixes, existing-vector repair, and database regression tests.
