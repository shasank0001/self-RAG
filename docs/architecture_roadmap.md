# Architecture & Expansion Roadmap: Agent Knowledge OS + Engineering Hub

This document defines the target architecture, technology choices, and phased implementation plan to evolve `self-RAG` from a workspace Self-RAG chat application into an **Agent Knowledge OS & Engineering Hub**.

For the full detailed technical blueprint, reference project patterns, schema specifications, and phase-by-phase checklist, see [Master Expansion Blueprint](expansion_blueprint.md).

---

## 1. Product Vision & Scope

**Core Story:** A permission-controlled, auto-synced workspace knowledge hub for engineering teams and AI agents. Knowledge stays fresh via automated connectors, retrieval is verified and benchmarked (hybrid search + reranking + Self-RAG), external agents consume workspace knowledge safely via **MCP**, and internal/external agents collaborate via **A2A** — all backed by workspace RBAC, audit trails, and observability.

### v1 Scope Guardrails
- **Permissions:** Bin-level RBAC for v1 (personal vs. company workspaces, roles, groups, and bin grants already implemented). Document-level upstream ACL mirroring is deferred to v2.
- **External Agents:** Read-only access for v1 (`list_bins`, `search_bins`, `ask_bins`, `get_document`, A2A research delegation). Write-back actions are deferred to v2.
- **Memory Layer:** Build the architectural seam in v1 (`pgvector` + LangGraph `AsyncPostgresSaver` checkpointer + `AsyncPostgresStore` long-term memory store) and enable background semantic/episodic extraction in Phase 6 without schema or graph rewrites.

---

## 2. Target Architecture

```text
                       ┌──────────────────────────────────────┐
                       │    React 19 + Vite + TS Frontend     │
                       │  Chat · Bins · Connectors · Agents   │
                       └──────────────────┬───────────────────┘
                                          │ REST + Streaming SSE
                                          ▼
┌───────────────────┐   MCP / A2A   ┌──────────────────────────────────────┐
│ External Agents   │◄─────────────►│        FastAPI Control Plane         │
│ (Claude, Cursor,  │  Streamable   │  Clerk JWT + Scoped API Key Auth    │
│  Remote A2A Peers)│  HTTP / JSON  │  REST (/api/v1) · /mcp · /a2a        │
└───────────────────┘               │  LangGraph Agent + Self-RAG Subgraph │
                                    └──────────┬──────────────────┬────────┘
                                               │                  │
                       ┌───────────────────────▼──┐    ┌──────────▼───────────┐
                       │ Postgres 17 + pgvector   │    │    Redis Broker      │
                       │ · App State & RBAC       │    │ · Celery Task Queues │
                       │ · Chunks (vector + BM25) │    │ · Rate Limiting      │
                       │ · LangGraph Checkpoints  │    └──────────┬───────────┘
                       │ · LangGraph Memory Store │               │
                       └──────────────────────────┘               ▼
                                                       ┌──────────────────────┐
                                                       │ Celery Worker & Beat │
                                                       │ · Ingestion Pipeline │
                                                       │ · Connector Syncs    │
                                                       │ · Memory Extraction  │
                                                       │ · Scheduled Digests  │
                                                       └──────────────────────┘
```

### Key Tech Stack Decisions
- **API & Orchestration:** Python 3.12+, FastAPI, Pydantic v2, LangGraph.
- **Database & Default Vector Store:** `pgvector/pgvector:pg17` (SQLAlchemy 2 async for API, sync `psycopg` for Alembic & Celery workers). `PgVectorIndex` is the default zero-config vector backend; `PineconeVectorIndex` remains available via config.
- **Background Jobs & Scheduling:** Redis + Celery Worker + Celery Beat (replaces in-process `asyncio` polling worker).
- **Blob Storage:** Pluggable `ObjectStore` abstraction (local/shared volume for local Docker dev, S3/MinIO-ready for multi-node deployments).
- **Observability:** OpenTelemetry tracing + `prometheus_client` metrics + secret-redacting JSON logs.
- **Frontend:** React 19, TypeScript strict, Vite, TanStack Query, Zustand, Tailwind v4, accessible UI primitives, `react-markdown`.

---

## 3. Phased Roadmap

### Phase 0 — Foundation Cleanup & Infra Upgrade (Current)
1. **Backend Hygiene & Reliability**
   - Replace unbounded in-memory `MetricsRegistry` with `prometheus_client`.
   - Make `RateLimitMiddleware` bounded (LRU/TTL) and Redis-capable when `REDIS_URL` is configured.
   - Move synchronous Clerk JWKS verification off the async event loop (`asyncio.to_thread`).
   - Pool shared `httpx.AsyncClient` instances in application lifespan instead of instantiating per request.
   - Release DB row locks before slow external parsing/embedding/vector HTTP calls in ingestion.
   - Add pluggable `ObjectStore` abstraction for uploaded files.
2. **Database, `pgvector`, and Celery Infrastructure**
   - Upgrade `docker-compose.yml` Postgres to `pgvector/pgvector:pg17` and add `redis`, `celery-worker`, and `celery-beat` services.
   - Add Alembic migration creating `pgvector` extension and `document_chunks` table (dense embedding + `tsvector` generated column for Phase 2 hybrid search).
   - Implement `PgVectorIndex` as the default `VectorIndex` backend while keeping `PineconeVectorIndex` and `InMemoryVectorIndex` supported.
   - Migrate background ingestion execution from the in-process polling loop to Celery tasks (keeping a graceful local fallback mode for tests/dev without Redis).
3. **Frontend Modularization & Cleanup**
   - Add typed `ApiError` and React `ErrorBoundary`.
   - Split monolithic `useChat.ts` into feature-scoped hooks/modules (`bins`, `sessions`, `chat`, `history`) and fix the `useHistoryList` N+1 query and timestamp bug.
   - Persist active workspace context safely (so future OAuth redirects preserve workspace selection).
   - Split `SettingsPage.tsx` into modular tab components and replace `window.confirm` with accessible confirmation dialogs.
   - Replace hand-rolled Markdown rendering in `MessageContent.tsx` with `react-markdown` + `remark-gfm`.

### Phase 1 — Document Lifecycle & UX Polish
- Individual document deletion (atomic DB + vector + object cleanup).
- Document versioning/replacement without duplicate vectors.
- Source preview drawer in chat citations and bin detail views.

### Phase 2 — Retrieval Core, Real Streaming & Eval Ablations
- Upgrade `LLMRouter` for native tool calling (`tools`, `tool_calls`, `role="tool"`) and true token streaming (`stream=True`).
- Upgrade LangGraph with `AsyncPostgresSaver` (multi-turn conversation history) + `AsyncPostgresStore` (long-term memory seam) + step/cost guardrails.
- Implement Hybrid Search (`pgvector` dense + Postgres `tsvector` BM25 + Reciprocal Rank Fusion) + Cross-Encoder Reranker.
- Upgrade `backend/scripts/run_phase4_evals.py` to output a reproducible **Ablation Table** (Dense → Hybrid → Reranker → Self-RAG) for the root README.
- Refactor frontend streaming store to session-keyed structured execution timelines (thinking, retrieval, tool calls, citations).

### Phase 3 — Automated Data Connectors (Onyx Pattern)
- Add `Connector`, encrypted `ConnectorCredential`, `SyncRun`, and external source columns (`external_id`, `content_hash`, `source_updated_at`, tombstones) on `Item`.
- Build 3 production-quality connectors on Celery + Celery Beat:
  1. **Web Crawler** (URL / sitemap — zero OAuth setup for instant local demos)
  2. **Notion**
  3. **Google Drive**
- Incremental delta sync, rate-limit backoff retries, upstream deletion cleanup, and Connector management UI.

### Phase 4 — Inbound MCP Server (Read-Only, RBAC-Scoped)
- Add unified `Principal` auth model supporting Clerk user JWTs and scoped workspace API keys (`sk_ws_...`).
- Mount Streamable HTTP MCP server (`FastMCP`) onto FastAPI at `/mcp`.
- Expose read-only tools: `list_bins`, `search_bins`, `ask_bins`, `get_document` with full `authorization.py` RBAC enforcement, audit logging, and usage rollups.

### Phase 5 — Two-Way A2A Protocol + Companion Demo Agent
- Publish workspace/app Agent Card at `/.well-known/agent.json` and JSON-RPC `/a2a` endpoint backed by the LangGraph Self-RAG agent.
- Add Workspace A2A Peer Registry UI + outbound A2A delegation tool with approval/guardrails in chat.
- Ship a lightweight companion A2A peer agent container in `docker-compose.yml` (e.g., Live Web/Docs Research Agent) for out-of-the-box local demos.

### Phase 6 — Long-Term Memory Layer & Scheduled Digests
- Enable background semantic & episodic memory extraction into LangGraph `AsyncPostgresStore` + Memory inspector/management UI.
- Add Celery Beat-driven **Scheduled Digests** summarizing newly synced/changed documents per Bin.
