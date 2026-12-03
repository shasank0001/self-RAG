# Master Expansion Blueprint — Agent Knowledge OS + Engineering Hub

> **Source of truth for all phases.** Keep this document updated at the end of every phase so future sessions stay aligned on architecture, schemas, reference patterns, security invariants, and acceptance gates.
>
> *(Stored under `docs/expansion_blueprint.md` rather than `*_plan.md` because `**/*_plan.md` is gitignored.)*

---

## 1. Product Positioning & Resume Story

We are evolving `self-RAG` from a workspace RAG chat app into an **Agent Knowledge OS & Engineering Hub**:

- **Engineering Hub:** Teams organize runbooks, design docs, and web documentation in permission-controlled **Bins**, keep them fresh automatically via scheduled connectors, inspect versioned sources inline, and receive scheduled digests of what changed.
- **Agent Knowledge OS:** The exact same permission-controlled knowledge layer powers external AI tools (**MCP Server** for Claude, Cursor, etc.), collaborates with remote specialist agents (**A2A Protocol** with a companion demo agent in Docker Compose), and maintains inspectable short- and long-term **Agent Memory**.

### v1 Scope Guardrails
1. **Bin-level RBAC** for v1 (personal vs. company workspaces, roles, groups, and explicit bin grants). Source-level ACL mirroring from Drive/Notion is deferred to v2.
2. **Read-only external agents** for v1 (`list_bins`, `search_bins`, `ask_bins`, `get_document`, and read-only A2A research delegation). Write-back tools are deferred to v2.
3. **Zero-config local demos:** `pgvector/pgvector:pg17` is the default vector + full-text store (Pinecone remains supported via config), and Redis + Celery + a demo A2A peer run via Docker Compose.
4. **Memory seam in v1, full extraction in Phase 6:** Compile LangGraph with `AsyncPostgresSaver` + `AsyncPostgresStore` in Phase 2 so adding background semantic/episodic extraction in Phase 6 requires zero schema or graph rewrites.

---

## 2. Reference Projects & Architectural Patterns Adopted

| Capability | Reference Project / Spec | Pattern Adopted | Our Adaptation |
| --- | --- | --- | --- |
| **Connectors & Incremental Sync** | **Onyx (formerly Danswer)** | FastAPI control plane writes job/run rows to Postgres → enqueues via Redis → Celery workers perform delta fetch (`external_id`, `content_hash`, `updated_at`), exponential backoff on HTTP 429, and tombstone deletion. | Use **Celery + Redis + Celery Beat** with `NullPool` async DB sessions inside tasks; bin-level ACLs for v1; start with 3 high-signal connectors (Web Crawler, Notion, Google Drive). |
| **Document Intelligence & Retrieval** | **RAGFlow** + Production RAG Evals | Structure-aware parsing, Hybrid Search (BM25 + Dense Vectors + Reciprocal Rank Fusion), Cross-Encoder Reranking, and quantitative ablation benchmarks. | Implement hybrid search natively in Postgres (`pgvector` cosine + `tsvector` GIN BM25 + RRF) with optional Pinecone backend; upgrade `backend/scripts/run_phase4_evals.py` to output a reproducible README **Ablation Table**. |
| **MCP Tool/Resource Bridge** | **SurfSense** + **FastMCP / Official Python `mcp` SDK** | Standardize live context access via Streamable HTTP MCP instead of custom REST wrappers. | Mount `FastMCP` ASGI app directly onto FastAPI at `/mcp` so it shares lifespan, `Principal` auth (Clerk JWT + scoped workspace API keys), `authorization.py` RBAC, usage rollups, and audit logs with zero extra microservice. |
| **Agent-to-Agent Collaboration** | **Google A2A Protocol (`a2a-sdk`)** + **LangGraph** | Publish `/.well-known/agent.json` Agent Card + JSON-RPC task/streaming endpoints for cross-framework agent delegation. | Two-way A2A: expose our Self-RAG agent as an A2A server AND add an outbound A2A client tool + Workspace Peer Registry in chat, plus 1 lightweight companion A2A peer agent in `docker-compose.yml`. |
| **Agent Memory Layer** | **LangGraph Store (`AsyncPostgresStore`)** + **LangMem** | Split short-term thread checkpoints (`AsyncPostgresSaver`) from cross-thread long-term **semantic** (facts/preferences) and **episodic** (past interaction summaries) memory in Postgres + `pgvector`. | Scope namespaces by `(workspace_id, user_id, memory_type)`, extract memories asynchronously via Celery post-turn, and expose a user-facing Memory Inspector UI to view/delete stored memories. |

---

## 3. Non-Negotiable Engineering & Security Invariants

1. **Server-authoritative RBAC:** Every REST, SSE, MCP, and A2A endpoint enforces workspace membership and `bin_access_clause` / `require_bin_access` against live Postgres state. Inaccessible resources return `404`; visible read-only mutations return `403`.
2. **Safe serialization & atomic cleanup:** Document/bin deletions and replacements serialize safely against in-flight ingestion (`FOR SHARE` during ingestion, `FOR UPDATE` on bin/item mutations). Never leave deleted documents searchable in `document_chunks` or external vector namespaces.
3. **No raw content or secrets in logs/audits:** Preserve `RedactionFilter`, never log OAuth tokens, API keys, or private document bodies, and encrypt connector credentials at rest (Fernet/KMS) before Phase 3.
4. **UI design consistency:** Retain the Fraunces headings, Manrope body, `#0f5f58` teal primary accent, white surfaces, `#d9e1ea` borders, accessible keyboard/focus dialogs (`ConfirmDialog`), and responsive desktop/mobile behavior (`frontend-design` skill).
5. **Verification gate per phase:** Every phase must pass `make test`, `cd frontend && npm test && npm run build`, and migration checks before moving to the next phase.

---

## 4. Phase-by-Phase Technical Plan & Progress Tracker

### Phase 0 — Foundation Cleanup & Infra Upgrade ✅ COMPLETED
- [x] Bounded `prometheus_client` metrics ([metrics.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/observability/metrics.py))
- [x] Bounded LRU + Redis Lua rate limiter ([rate_limit.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/api/middleware/rate_limit.py))
- [x] Non-blocking Clerk JWKS (`asyncio.to_thread`), pooled `httpx.AsyncClient` ([http_client.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/core/http_client.py)), `ObjectStore` ([storage.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/storage.py)), shared `FOR SHARE` bin lock in ingestion
- [x] `pgvector/pgvector:pg17` + `document_chunks` table & migration `20261201_0007` + `PgVectorIndex` default
- [x] Redis + Celery worker + Celery Beat in `docker-compose.yml` & [app/worker/](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/worker/celery_app.py)
- [x] Frontend typed `ApiError`, `ErrorBoundary`, `ConfirmDialog`, `react-markdown` + `remark-gfm`, workspace persistence, modular hooks (`useBins`, `useSessions`, `useChatStream`), fixed `useHistoryList` N+1

---

### Phase 1 — Document Lifecycle & Source Preview Drawer ✅ COMPLETED
**Goal:** Close the core document-management gaps before adding automated connectors so manual uploads and synced connector docs share one clean versioning, deletion, and preview foundation.

- [x] **Database & Migration (`20261201_0008_document_versions.py`):**
  - Added `current_version` and `change_note` on `items` ([item.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/models/item.py)).
  - Added `item_versions` model ([item_version.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/models/item_version.py)) and reversible backfill migration ([20261201_0008_document_versions.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/alembic/versions/20261201_0008_document_versions.py)).
- [x] **Backend APIs ([documents.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/api/v1/routes/documents.py) + [services/documents.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/documents.py)):**
  - `GET /api/v1/bins/{bin_id}/documents` returns `version`, `change_note`, `media_type`, `source_type`, `updated_at`, `status`, `last_error`.
  - `GET /api/v1/bins/{bin_id}/documents/{item_id}/preview?chunk_id=...` returns document metadata, version history, ordered chunks (from `document_chunks` with raw/parsed fallback), and `highlighted_chunk_id`.
  - `POST /api/v1/bins/{bin_id}/documents/{item_id}/replace` increments version, records `ItemVersion`, queues re-ingestion (purging stale vectors before upsert), and audits `document.replaced`.
  - `DELETE /api/v1/bins/{bin_id}/documents/{item_id}` serializes against in-flight ingestion, purges vectors first, removes stored files across versions, audits `document.deleted`, and deletes the SQL row.
  - Extended `Citation` ([state.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/state.py), [answer_generator.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/nodes/answer_generator.py)) with `bin_id`, `item_id`, and `version` provenance.
- [x] **Frontend UI:**
  - Built [SourcePreviewDrawer.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/SourcePreviewDrawer.tsx) with version history, download, and highlighted cited passages.
  - Upgraded [BinDetails.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/BinDetails.tsx) with `v{n}` badges, Preview, Replace (with change note), and confirmed Delete (role-gated).
  - Wired one-click citation inspection in [CitationPanel.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/CitationPanel.tsx), [ChatPage.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/pages/ChatPage.tsx), and [HistoryPage.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/pages/HistoryPage.tsx).

---

### Phase 2 — Retrieval Core, Real Streaming, LangGraph Memory Seam & Eval Ablations ✅ COMPLETED
- [x] **LLM Router Upgrade:** Added native tool calling (`ToolCall`, `ToolDefinition`, `role="tool"`, `tool_choice`, `response_format`) and true live token streaming (`stream=True` SSE / NDJSON + provider fallback before first token) in [state.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/state.py), [llm_router.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/router/llm_router.py), [answer_generator.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/nodes/answer_generator.py), [graph.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/graph.py), and [chat.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/api/v1/routes/chat.py).
- [x] **Hybrid Search + Reranking:**
  - Implemented `reciprocal_rank_fusion` + `query_hybrid` on `PgVectorIndex` (`pgvector` cosine + Postgres `ts_rank_cd(content_tsv, plainto_tsquery(...))`) and `InMemoryVectorIndex` ([vector_index.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/ingestion/vector_index.py)).
  - Added pluggable `Reranker` (`NoOpReranker`, `LexicalCrossReranker`, `CohereReranker` with fallback) in [reranker.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/retrieval/reranker.py), configured via [pipeline_config.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/core/pipeline_config.py) & [config.yaml](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/config.yaml).
- [x] **LangGraph Checkpointer + Memory Seam + Guardrails:**
  - Added [memory.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/memory.py) (`MemoryLayer` with `AsyncPostgresSaver` + `AsyncPostgresStore` and in-memory fallback, workspace/user namespace isolation).
  - Wired multi-turn `conversation_history` + `memory_context`, hard `max_steps` & `max_estimated_cost_usd` guardrails, and reusable `invoke_knowledge_search` subgraph entrypoint in [graph.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/graph.py) & [chat_service.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/chat_service.py).
- [x] **Structure-Aware Chunking & Metadata Filtering:**
  - Upgraded [chunking.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/ingestion/chunking.py) to split by Markdown heading hierarchy (`#`–`####`), keep fenced code blocks and Markdown tables intact, attach contextual embedding headers (`[Source: ... | Section: ...]`), and store `file_ext`, `section_heading`, `section_path`, `has_code`, `has_table`, and `connector_id` in `metadata_json`.
  - Added allow-listed `RetrievalFilters` + safe automatic query-to-filter extraction with unfiltered fallback in [filters.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/retrieval/filters.py) and [retrieval.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/nodes/retrieval.py), plus collapsible `"Filter sources"` controls in [ChatPage.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/pages/ChatPage.tsx).
- [x] **Eval Harness & Ablation Table:**
  - Added 4-mode ablation suite (`dense_only` → `hybrid_rrf` → `hybrid_rerank` → `full_self_rag`) in [ablation.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/pipeline/evals/ablation.py) + `--ablation` CLI flag in [run_phase4_evals.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/scripts/run_phase4_evals.py).
- [x] **Frontend Streaming Timeline:**
  - Keyed stream state by `sessionId` in [chatStore.ts](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/store/chatStore.ts), added `tool_call`/`tool_result`/`agent_handoff` SSE parsing in [sse.ts](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/lib/stream/sse.ts) & [useSSE.ts](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/hooks/useSSE.ts), and upgraded [ThinkingPanel.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/ThinkingPanel.tsx) into a unified vertical-rail Execution Timeline consistently placed above assistant messages in [ChatPage.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/pages/ChatPage.tsx) & [HistoryPage.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/pages/HistoryPage.tsx).

---

### Phase 3 — Automated Data Connectors (Onyx Pattern) ✅ COMPLETED
- [x] **Schema & Encryption (`connectors`, `connector_credentials`, `sync_runs` + external fields on `items`):**
  - Added Fernet credential encryption at rest (`CONNECTOR_ENCRYPTION_KEY`) in [crypto.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/core/crypto.py) (fails closed outside local/dev environments, never logs or returns plaintext tokens).
  - Added `Connector`, `ConnectorCredential`, and `SyncRun` models in [connector.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/models/connector.py), extended `Item` with `connector_id`, `external_id`, `external_url`, `source_updated_at`, `deleted_at`, and `ItemSourceType.{WEB,NOTION,GDRIVE}` in [item.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/models/item.py) + reversible migration [20261201_0009_connectors.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/alembic/versions/20261201_0009_connectors.py).
- [x] **3 v1 Connectors + Delta Sync Engine:**
  - **Web Crawler** ([web_crawler.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/connectors/web_crawler.py)): single-page, same-origin BFS crawl, and XML sitemap modes with SSRF protection, structure-preserving HTML-to-Markdown conversion, and removed-URL tombstone detection.
  - **Notion** ([notion.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/connectors/notion.py)): Notion REST API block-to-Markdown conversion, `last_edited_time` incremental cursor, archived-page deletion handling, and HTTP 429 retry metadata.
  - **Google Drive** ([gdrive.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/connectors/gdrive.py)): Drive v3 Changes API incremental cursor, Google Docs/Sheets/Slides export + PDF/DOCX/TXT/MD download, refresh-token support, and trashed/removed deletion detection.
  - **Incremental Sync Engine & Celery Scheduling** ([sync_engine.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/connectors/sync_engine.py), [tasks.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/worker/tasks.py), [celery_app.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/worker/celery_app.py)): add/update/skip/tombstone delta sync with vector purge, dedicated `connectors` queue, HTTP 429 exponential backoff retries, and Celery Beat periodic scheduler.
- [x] **REST API & Frontend `Settings → Sources` UI:**
  - Added RBAC-enforced CRUD, manual sync trigger, and run history endpoints in [connectors.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/api/v1/routes/connectors.py).
  - Added [ConnectorSourcesPanel.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/ConnectorSourcesPanel.tsx) mounted under the `"Sources"` tab in [SettingsPage.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/pages/SettingsPage.tsx) (available in both Personal and Company workspaces).

---

### Phase 4 — Inbound MCP Server (Read-Only, RBAC-Scoped) ✅ COMPLETED
- [x] **Unified `Principal` Auth & Scoped API Keys:**
  - Added `ApiKey` model ([api_key.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/models/api_key.py)), reversible migration [20261201_0010_api_keys.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/alembic/versions/20261201_0010_api_keys.py), and `Principal` auth ([principal.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/auth/principal.py)) supporting both Clerk JWTs and SHA-256 hashed `srk_*` API keys with workspace/bin-level RBAC scoping, expiration, and revocation.
  - Added workspace-scoped CRUD/revocation routes (`GET/POST /api/v1/api-keys`, `DELETE /api/v1/api-keys/{id}`) with one-time plaintext reveal and audit logging in [api_keys.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/api/v1/routes/api_keys.py).
- [x] **Mounted Streamable HTTP MCP Server (`/mcp`):**
  - Mounted JSON-RPC 2.0 Streamable HTTP MCP endpoint ([server.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/mcp/server.py), [tools.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/mcp/tools.py)) sharing FastAPI `Principal` auth, `authorization.py`, `invoke_knowledge_search`, and `workspace_audit_events`.
  - Exposed 4 read-only MCP tools (`list_bins`, `search_bins`, `ask_bins`, `get_document`) with strict bin-scope enforcement.
- [x] **Frontend UI (`Settings → API & MCP`):**
  - Added [ApiKeysMcpPanel.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/ApiKeysMcpPanel.tsx) in [SettingsPage.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/pages/SettingsPage.tsx) with bin-scoped key generation, one-time copyable reveal, ready-to-paste Cursor/Claude Desktop MCP config snippet, and confirmed revocation.

---

### Phase 5 — Two-Way A2A Protocol + Companion Demo Agent ✅ COMPLETED
- [x] **Inbound A2A Server:**
  - Published public Agent Card at `/.well-known/agent.json` and `/.well-known/agent-card.json` plus authenticated `/a2a` JSON-RPC 2.0 endpoint (`message/send`, `message/stream` SSE, `tasks/get`, `tasks/cancel`) backed by `A2ATask`, `Principal` auth, and `invoke_knowledge_search` in [server.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/a2a/server.py).
- [x] **Outbound A2A Delegation & Peers API:**
  - Added `A2APeer` and `A2ATask` models ([a2a.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/models/a2a.py)), reversible migration [20261201_0011_a2a.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/alembic/versions/20261201_0011_a2a.py), SSRF-hardened discovery/delegation client ([client.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/a2a/client.py)), and RBAC-scoped peers API with human-in-the-loop approval guard ([a2a_peers.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/api/v1/routes/a2a_peers.py)).
- [x] **Built-in Demo Companion Agent & UI:**
  - Added standalone [companion-agent/app.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/companion-agent/app.py) + Dockerfile wired into [docker-compose.yml](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/docker-compose.yml) on port `8010`.
  - Added [A2APeersPanel.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/A2APeersPanel.tsx) under the `"Agents (A2A)"` tab in [SettingsPage.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/pages/SettingsPage.tsx).

---

### Phase 6 — Long-Term Memory Layer & Scheduled Digests ✅ COMPLETED
- [x] **Long-Term Memory (`user_memories` + Chat Recall + Celery Extraction):**
  - Added `UserMemory` model ([memory_and_digest.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/models/memory_and_digest.py)) + reversible migration [20261201_0012_memories_and_digests.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/alembic/versions/20261201_0012_memories_and_digests.py).
  - Implemented workspace-isolated memory recall (`recall_relevant_memories`) wired into chat turns, secret-safe post-turn extraction (`extract_candidate_memories` + `extract_turn_memories_task`), and CRUD API in [memory_service.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/memory_service.py), [memories.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/api/v1/routes/memories.py), and [chat_service.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/chat_service.py).
  - Added **Memories** UI panel ([MemoriesPanel.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/MemoriesPanel.tsx)) to inspect, filter, add, toggle, and delete memories.
- [x] **Scheduled Digests (`digest_schedules`, `digest_runs` + Celery Beat):**
  - Implemented daily/weekly digest generation with per-document version citations, Celery Beat `schedule_due_digests` + `run_digest_task` on the `digests` queue, and REST API + Markdown export endpoint in [digests.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/services/digests.py), [routes/digests.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/api/v1/routes/digests.py), and [tasks.py](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/backend/app/worker/tasks.py).
  - Added **Digests** schedule manager, in-app inbox, Markdown renderer, and export in [DigestsPanel.tsx](file:///home/shasank/shasank/Deep_learing/projects/self-RAG/frontend/src/components/DigestsPanel.tsx).
