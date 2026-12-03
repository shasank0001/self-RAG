<div align="center">

# Self-RAG Atlas

**Open-source Agent Knowledge OS & Self-Reflective RAG Platform**

Hybrid `pgvector` HNSW + BM25 retrieval, self-correcting LangGraph generation, RBAC workspaces, automated connectors, inbound **MCP** server, two-way **A2A** multi-agent orchestration, semantic long-term memory, and scheduled executive digests.

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![PostgreSQL 17 + pgvector](https://img.shields.io/badge/PostgreSQL_17-pgvector_HNSW-4169E1?logo=postgresql&logoColor=white)](https://github.com/pgvector/pgvector)
[![MCP](https://img.shields.io/badge/Protocol-MCP_2025--03--26-6366F1)](https://modelcontextprotocol.io/)
[![A2A](https://img.shields.io/badge/Protocol-A2A_JSON--RPC_2.0-0F766E)](https://google.github.io/A2A/)

[Features](#-features) • [Architecture](#-architecture) • [Quick Start](#-quick-start) • [MCP Integration](#-mcp-server-cursor--claude-desktop) • [A2A Protocol](#-two-way-a2a-multi-agent-protocol) • [Configuration](#-configuration) • [Testing](#-testing) • [Contributing](#-contributing)

</div>

---

## Why Self-RAG Atlas?

Most open-source RAG apps stop at *"chunk a PDF, stuff top-k into a prompt, hope it doesn't hallucinate."* **Self-RAG Atlas** is built as a complete, production-grade **Knowledge Operating System** that both humans and external AI agents can trust:

- **Self-Reflective Grounding (Self-RAG):** A LangGraph state machine decides whether retrieval is needed, grades every chunk for relevance, rewrites weak queries, verifies generated answers against retrieved evidence, and self-corrects with live `draft_reset` SSE streaming if hallucinations are detected.
- **Zero-Pinecone Hybrid Search on Postgres:** Dense cosine search (`pgvector` partial HNSW index for 1536-dim vectors) fused with PostgreSQL GIN full-text search (`tsvector`) via **Reciprocal Rank Fusion (RRF)**, followed by cross-encoder/LLM reranking and JSONB metadata filtering.
- **Enterprise Access Boundaries Everywhere:** Personal and multi-tenant Company workspaces (`owner`, `admin`, `editor`, `viewer`), departments/projects, and `private` / `workspace` / `restricted` **Bins** enforced consistently across Chat, conversation history, SSE replay, document downloads, MCP tools, A2A tasks, and scheduled digests.
- **First-Class Agent Protocols:** Connect Cursor or Claude Desktop directly to your workspace over **Streamable HTTP MCP** (`/mcp`) with scoped API keys, or collaborate bidirectionally with external agents over **A2A** (`/.well-known/agent.json`, `/a2a`) with human-in-the-loop (HITL) approval directly inside Chat.

---

## ✨ Features

| Category | Capabilities |
| --- | --- |
| **Core Self-RAG Pipeline** | LangGraph reflection loop (`retrieval_decision` → `retrieval` → `relevance_grader` ⇄ `query_rewriter` → `answer_generator` ⇄ `hallucination_grader`), multi-provider `LLMRouter` (OpenRouter, OpenAI, Cerebras, Ollama) with retries & fallback chain, and resumable SSE streaming with `Last-Event-ID` cursors. |
| **Hybrid Retrieval & Chunking** | Structure-aware Markdown/section/code/table chunking, `pgvector` partial expression HNSW index + GIN `tsvector` lexical search fused with RRF, reranking, and deterministic/auto JSONB `RetrievalFilters` (`source_type`, `file_ext`, `source_name`, `section_heading`). |
| **Document Lifecycle** | Drag-and-drop uploads (`.pdf`, `.docx`, `.txt`, `.md`), immutable `ItemVersion` tracking with change notes, in-place document replacement, tombstoned deletions, and a slide-over `SourcePreviewDrawer` highlighting cited passages. |
| **Automated Connectors** | Incremental delta sync via Celery + Redis (`Web Crawler` with SSRF/redirect hardening & sitemap support, `Notion`, `Google Drive` with OAuth token refresh), Fernet-encrypted credentials at rest, and hourly/daily Celery Beat scheduling. |
| **Inbound MCP Server** | Mounted Streamable HTTP JSON-RPC 2.0 endpoint at `/mcp` authenticated via SHA-256 hashed scoped API keys (`srk_*`) with optional per-bin restrictions. Tools: `list_bins`, `search_bins`, `ask_bins`, `get_document`. |
| **Two-Way A2A Protocol** | Public Agent Card at `/.well-known/agent.json`, inbound `message/send`, live-streaming `message/stream`, `tasks/get`, and `tasks/cancel` at `/a2a`. Outbound SSRF-hardened peer discovery & delegation right inside Chat with HITL approval cards, plus a bundled `companion-agent` Docker service. |
| **Semantic Long-Term Memory** | Workspace-isolated `UserMemory` (`semantic` & `episodic`) with secret-redaction guards, `pgvector` embeddings + hybrid cosine-similarity recall, prompt-injection fencing (`<user_memory>`), and live Chat sidebar visibility. |
| **Scheduled Digests** | Daily/weekly digests powered by Celery Beat that read `DocumentChunk` excerpts (including PDFs & DOCXs), synthesize structured Executive Briefs via `LLMRouter` (with offline fallback), export Markdown, and render clickable source citations. |
| **Observability & Hardening** | OpenTelemetry tracing, Prometheus metrics, Redis-backed token-bucket rate limiting, request body size caps, `x-request-id` correlation, workspace audit logs, and usage cost rollups. |

---

## 🏗 Architecture

```mermaid
flowchart TD
    UI["React 19 + Vite Frontend<br/>(Code-Split SPA · SSE Client · Grouped Settings)"]
    MCPClient["External AI Clients<br/>(Cursor · Claude Desktop · Windsurf)"]
    ExtAgent["External A2A Agents<br/>(Bundled Companion Agent · Custom Peers)"]

    subgraph Backend["FastAPI Backend (Python 3.12+)"]
        API["REST API (/api/v1/*)<br/>Clerk JWT + Workspace RBAC"]
        MCP["Inbound MCP Server (/mcp)<br/>Scoped API Keys (srk_*)"]
        A2A["Two-Way A2A (/a2a & /.well-known/agent.json)<br/>SSRF-Hardened Client + HITL Guard"]
        Graph["LangGraph Self-RAG Engine<br/>Hybrid Search · Grading · Self-Correction"]
        Router["Multi-Provider LLM & Embedding Router<br/>(OpenRouter · OpenAI · Cerebras · Ollama)"]
    end

    subgraph Async["Background Workers"]
        Worker["Celery Worker<br/>(Ingestion · Connectors · Memories · Digests)"]
        Beat["Celery Beat<br/>(Scheduled Syncs & Digests)"]
    end

    subgraph Data["Persistence & Storage"]
        PG[("PostgreSQL 17 + pgvector<br/>HNSW 1536-dim · GIN tsvector · RBAC · Audit")]
        Redis[("Redis 7<br/>Celery Broker · Rate Limiting")]
        Files["Object Store (Uploads)"]
    end

    UI -->|"HTTPS + SSE"| API
    MCPClient -->|"Streamable HTTP JSON-RPC"| MCP
    ExtAgent <-->|"A2A JSON-RPC / SSE"| A2A

    API --> Graph
    MCP --> Graph
    A2A --> Graph
    Graph --> Router
    Graph --> PG

    API --> Redis
    Beat --> Redis
    Redis --> Worker
    Worker --> PG
    Worker --> Files
    Worker --> Router
```

### Self-RAG Reflection Flow

```mermaid
flowchart LR
    Q["User Query +<br/>Metadata Filters +<br/>Semantic Memory"] --> RD["retrieval_decision"]
    RD -->|"Parametric"| AG["answer_generator<br/>(Live Token Stream)"]
    RD -->|"Grounded"| RET["Hybrid Retrieval<br/>(pgvector HNSW + BM25 + RRF + Rerank)"]
    RET --> RG["relevance_grader"]
    RG -->|"Relevant"| AG
    RG -->|"Weak & retries left"| QR["query_rewriter"] --> RET
    AG --> HG["hallucination_grader"]
    HG -->|"Supported"| DONE["Persist + Citations +<br/>Memory Extraction"]
    HG -->|"Unsupported"| RESET["SSE draft_reset"] --> AG
```

---

## 🚀 Quick Start

### Prerequisites

- **Docker & Docker Compose** (PostgreSQL 17 + `pgvector`, Redis 7, Companion Agent)
- **Python 3.12+** with [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`
- **Node.js 20+** with `npm` or `pnpm`
- A [Clerk](https://clerk.com/) publishable/secret key pair (or set `VITE_BYPASS_AUTH=true` for local UI previews)
- At least one LLM/embedding provider key (`OPENROUTER_API_KEY`, `OPENAI_API_KEY`, or local Ollama)

### 1. Clone & Configure Environment

```bash
git clone https://github.com/shasank0001/self-RAG.git
cd self-RAG

cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env
```

Generate a Fernet encryption key for storing connector & A2A peer secrets at rest:

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Add the generated key to `CONNECTOR_ENCRYPTION_KEY` in `backend/.env` along with your `OPENROUTER_API_KEY` (or `OPENAI_API_KEY`) and Clerk keys.

### 2. Start Infrastructure & Run Migrations

```bash
# Start Postgres 17 (with pgvector) and Redis 7
docker compose up -d postgres redis

# Install backend & frontend dependencies
make setup

# Apply all Alembic migrations (0001 -> 0013 including pgvector HNSW indexes)
make db-upgrade
```

> **Tip:** If port `5432` is already in use locally, run `POSTGRES_PORT=5433 docker compose up -d postgres` and override `ALEMBIC_DATABASE_URL` / `DATABASE_URL` accordingly.

### 3. Run the Stack Locally

In separate terminals:

```bash
make dev-backend   # FastAPI API, /mcp, /a2a on http://localhost:8000
make dev-frontend  # Vite React 19 UI on http://localhost:5173
make dev-worker    # Optional: Celery worker (falls back to in-process if omitted)
make dev-beat      # Optional: Celery Beat for scheduled connector syncs & digests
```

To also run the bundled **Companion A2A Agent** on `http://127.0.0.1:8010`:

```bash
docker compose --profile dev up -d --build companion-agent
```

Or spin up the entire development stack (Postgres, Redis, Backend, Celery Worker, Celery Beat, Companion Agent, MailHog) via Docker Compose:

```bash
docker compose --profile dev up -d --build
```

---

## 🔌 MCP Server (Cursor & Claude Desktop)

Self-RAG Atlas exposes a read-only, RBAC-scoped **Streamable HTTP MCP server** at `/mcp`.

1. Open **Settings → Developer & Integrations → API & MCP** in the web UI.
2. Create a scoped API key (`srk_*`) optionally restricted to specific **Bins** and an expiration window.
3. Add the snippet to your MCP client (e.g. `.cursor/mcp.json` or Claude Desktop config):

```json
{
  "mcpServers": {
    "self-rag-atlas": {
      "url": "http://localhost:8000/mcp",
      "headers": {
        "Authorization": "Bearer srk_your_scoped_key_here",
        "X-Workspace-ID": "optional-company-workspace-uuid"
      }
    }
  }
}
```

### Exposed MCP Tools

| Tool | Description |
| --- | --- |
| `list_bins` | Lists all knowledge bins accessible to the API key / workspace principal. |
| `search_bins` | Runs hybrid `pgvector` HNSW + BM25 + RRF search with optional `RetrievalFilters`. |
| `ask_bins` | Executes the full Self-RAG pipeline and returns a grounded answer with citations. |
| `get_document` | Retrieves document metadata, version history, and indexed chunks by `bin_id` + `item_id`. |

---

## 🤝 Two-Way A2A Multi-Agent Protocol

### Inbound (Other Agents Calling Self-RAG Atlas)

Discover capabilities via the public Agent Card:

```bash
curl -s http://localhost:8000/.well-known/agent.json | jq .
```

Send a grounded task (`message/send`) or stream incremental tokens (`message/stream`):

```bash
curl -N -X POST http://localhost:8000/a2a \
  -H "Authorization: Bearer srk_your_scoped_key_here" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": "demo-1",
    "method": "message/stream",
    "params": {
      "message": {
        "role": "user",
        "messageId": "msg-1",
        "parts": [{ "kind": "text", "text": "Summarize our pgvector HNSW migration plan." }]
      }
    }
  }'
```

### Outbound (Chat Delegating to External Agents with HITL)

1. Go to **Settings → Developer & Integrations → Agents (A2A)** and register the bundled Companion Agent (`http://companion-agent:8010/.well-known/agent.json` in Docker or `http://127.0.0.1:8010/.well-known/agent.json` locally).
2. Keep **Require human approval before delegating** enabled.
3. In **Chat → Filter sources → Delegate to agent (A2A)**, select the peer and ask a question. Self-RAG Atlas pauses with an inline **Approve & delegate** card, then streams live `tool_call`, `agent_handoff`, and `tool_result` events into the Activity timeline before synthesizing the combined grounded answer.

---

## ⚙️ Configuration

Key settings in `backend/.env` (see [backend/.env.example](backend/.env.example) for the complete list):

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+asyncpg://...` | Async PostgreSQL + `pgvector` connection string |
| `ALEMBIC_DATABASE_URL` | `postgresql+psycopg://...` | Sync PostgreSQL URL used by Alembic migrations |
| `VECTOR_INDEX_BACKEND` | `pgvector` | Vector backend (`pgvector`, `pinecone`, or `memory`) |
| `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` | `openrouter` / `openai/text-embedding-3-small` | Embedding provider & model (`1536` dims uses the partial HNSW index) |
| `OPENROUTER_API_KEY` / `OPENAI_API_KEY` | — | LLM & embedding provider credentials |
| `REDIS_URL` / `CELERY_BROKER_URL` | `redis://localhost:6379/0` | Redis URL for Celery tasks & distributed rate limiting |
| `INGESTION_WORKER_MODE` | `auto` | `celery`, `inprocess`, or `auto` (uses Celery when broker is configured) |
| `CONNECTOR_ENCRYPTION_KEY` | — | Fernet key for encrypting connector & A2A peer secrets at rest |
| `CLERK_ISSUER` / `CLERK_JWKS_URL` | — | Clerk JWT verification configuration |
| `A2A_ALLOWED_INTERNAL_HOSTS` | `companion-agent,localhost,127.0.0.1` | Explicitly allowlisted internal hosts for A2A peer discovery |

Pipeline node models, fallback chains, retrieval top-k, and chunking settings live in [backend/config/config.yaml](backend/config/config.yaml).

---

## 📁 Repository Structure

```text
self-RAG/
├── backend/
│   ├── alembic/versions/        # Linear migrations 0001 -> 0013 (pgvector, HNSW, RBAC, connectors, MCP, A2A, memories, digests)
│   ├── app/
│   │   ├── a2a/                 # Inbound /a2a JSON-RPC + SSE server, SSRF-hardened client, Chat HITL delegation
│   │   ├── api/                 # FastAPI v1 routes, request-id/rate-limit/body-size middleware
│   │   ├── auth/                # Clerk JWT verifier, unified Principal (JWT + srk_* API keys)
│   │   ├── mcp/                 # Mounted Streamable HTTP /mcp server (4 RBAC-scoped tools)
│   │   ├── models/              # SQLAlchemy 2 typed ORM models
│   │   ├── pipeline/            # LangGraph Self-RAG graph, nodes, prompts, and ablation evals
│   │   ├── router/              # Multi-provider LLMRouter (streaming, tool calling, fallback chain)
│   │   ├── services/            # Ingestion, structure-aware chunking, pgvector hybrid+RRF+rerank, connectors, memory, digests
│   │   └── worker/              # Celery app, tasks, and Beat schedules
│   └── tests/                   # 220+ unit, contract, security, and live PostgreSQL integration tests
├── frontend/
│   ├── src/
│   │   ├── components/          # ThinkingPanel, CitationPanel, SourcePreviewDrawer, Digests/Memories/Connectors/MCP/A2A panels
│   │   ├── hooks/               # TanStack Query hooks + resumable SSE stream engine
│   │   ├── pages/               # Code-split Bins, Chat, History, Settings, Invite, Auth pages
│   │   └── store/               # Zustand per-session stream state
│   └── tests/                   # Vitest + React Testing Library regression suite
├── companion-agent/             # Standalone A2A companion agent microservice (Dockerized, non-root)
├── docs/                        # Expansion blueprint, SSE contract, company collaboration spec, runbooks
├── docker-compose.yml           # Postgres 17 + pgvector, Redis 7, Backend, Celery Worker/Beat, Companion Agent
└── Makefile                     # Setup, dev, migration, and test shortcuts
```

---

## 🧪 Testing

### Backend (Unit + Live PostgreSQL 17 Integration)

```bash
# Fast unit & contract suite
make test

# Full suite including all PostgreSQL 17 + pgvector integration tests
cd backend && TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/selfrag uv run --extra dev pytest -q
```

### Frontend (Vitest + TypeScript Production Build)

```bash
cd frontend && npm test
cd frontend && npm run build
```

### Retrieval Ablation Evaluation

Benchmark dense-only vs. hybrid RRF vs. hybrid + rerank using the built-in ablation harness:

```bash
cd backend && uv run --extra dev pytest tests/test_phase2_ablation_evals.py -q
```

---

## 📚 Additional Documentation

- [Architecture & Expansion Blueprint](docs/expansion_blueprint.md)
- [Company Collaboration & RBAC Policy](docs/company_collaboration.md)
- [Chat SSE Streaming Contract](docs/phase5_sse_contract.md)
- [Operational Runbooks](docs/runbooks/)
- [Agentic Coding Guidelines](AGENTS.md)

---

## 🤝 Contributing

Contributions are welcome!

1. Fork the repository and create a feature branch (`git checkout -b feat/your-feature`).
2. Keep changes focused and add/update tests alongside code changes.
3. Run `make test` and `cd frontend && npm test && npm run build` before opening a Pull Request.
4. For schema changes, generate a reversible Alembic migration (`make db-revision m="describe change"`) and verify `make db-upgrade`.

---

## 📄 References & Acknowledgments

- **Self-RAG:** Asai et al., *Self-RAG: Learning to Retrieve, Generate, and Critique through Self-Reflection* ([arXiv:2310.11511](https://arxiv.org/abs/2310.11511))
- [LangGraph](https://langchain-ai.github.io/langgraph/) • [pgvector](https://github.com/pgvector/pgvector) • [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) • [Agent2Agent Protocol (A2A)](https://google.github.io/A2A/)
