<div align="center">

# Self-RAG Atlas

**Your team's AI knowledge hub — accurate answers grounded in your own files, with built-in access controls and AI tool integrations.**

Upload documents, sync Notion, Google Drive, or websites, and ask questions with clickable source citations. Answers are double-checked against your files before you see them, and everything respects your personal and company permissions.

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![PostgreSQL 17](https://img.shields.io/badge/PostgreSQL_17-pgvector-4169E1?logo=postgresql&logoColor=white)](https://github.com/pgvector/pgvector)
[![MCP Ready](https://img.shields.io/badge/MCP-Supported-6366F1)](https://modelcontextprotocol.io/)
[![A2A Ready](https://img.shields.io/badge/A2A-Supported-0F766E)](https://google.github.io/A2A/)

[What It Does](#-what-is-self-rag-atlas) • [Features](#-features) • [Quick Start](#-quick-start) • [Cursor & Claude Setup](#-connect-to-cursor-or-claude-desktop) • [Technical Details](#-technical-details) • [Contributing](#-contributing)

</div>

---

## What is Self-RAG Atlas?

Searching through scattered PDFs, Notion pages, Google Drive folders, and docs wikis slows teams down — and standard AI chatbots often make things up or leak private information.

**Self-RAG Atlas** solves both problems:

- **Organize knowledge into Bins:** Group files and synced sources into collections called **Bins** — either private to you or shared with your company, a department, or a specific project.
- **Answers that check their own work:** Instead of blindly guessing, the assistant checks whether it found good evidence, rewrites its search if needed, and verifies its answer against your actual documents before replying.
- **Click any citation to verify:** Every grounded answer links straight to the exact passage in the source document, complete with version history.
- **Bring your knowledge to other AI tools:** Connect **Cursor**, **Claude Desktop**, or other AI agents directly to your Bins using scoped API keys — with your permissions always enforced.

---

## ✨ Features

- **Smart Document Collections (Bins):** Drag and drop PDFs, Word docs, Markdown, and text files. Replace documents in place while keeping full version history and change notes.
- **Self-Checking Chat:** Streams answers in real time with a live activity timeline showing what the assistant searched and checked. Filter answers by source type, file format, or document name.
- **Personal & Company Workspaces:** Keep personal Bins completely private, or collaborate in a company workspace with roles (`owner`, `admin`, `editor`, `viewer`), invitations, departments, projects, and activity logs.
- **Auto-Syncing Sources:** Connect websites/docs (via built-in crawler or sitemap), Notion workspaces, or Google Drive folders to stay up to date automatically on an hourly or daily schedule.
- **Long-Term Memory:** Remembers your preferences and working context within each workspace (never shared across workspaces, and automatically blocks secrets or passwords).
- **Scheduled Digests:** Get daily or weekly AI-written summaries of what changed across your Bins, with clickable citations and one-click Markdown export.
- **Works with Cursor & Claude (MCP):** Create a read-only API key limited to specific Bins and search or ask questions right from your code editor or AI desktop app.
- **Collaborate with Other AI Agents (A2A):** Let other agents query your knowledge base, or delegate questions from Chat to external agents with a built-in **Approve & delegate** confirmation step.

---

## 🚀 Quick Start

### Prerequisites

- **Docker & Docker Compose** (runs the database and background services)
- **Python 3.12+** (with [`uv`](https://docs.astral.sh/uv/) or `pip`)
- **Node.js 20+** (with `npm` or `pnpm`)
- An API key for an AI model provider (`OPENROUTER_API_KEY`, `OPENAI_API_KEY`, or local Ollama)
- A [Clerk](https://clerk.com/) account for sign-in (or set `VITE_BYPASS_AUTH=true` for local preview mode)

### 1. Clone and configure

```bash
git clone https://github.com/shasank0001/self-RAG.git
cd self-RAG

cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env
```

Generate an encryption key for saving external source tokens safely:

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Paste that key into `CONNECTOR_ENCRYPTION_KEY` in `backend/.env`, along with your AI provider key and Clerk credentials.

### 2. Start the database and install dependencies

```bash
docker compose up -d postgres redis
make setup
make db-upgrade
```

> **Tip:** If port `5432` is already in use on your machine, start Postgres on another port with `POSTGRES_PORT=5433 docker compose up -d postgres` and update the database URLs in `backend/.env`.

### 3. Run the app

Start the backend and frontend in separate terminals:

```bash
make dev-backend    # API server on http://localhost:8000
make dev-frontend   # Web app on http://localhost:5173
```

Optional background services for scheduled syncs, digests, and the demo companion agent:

```bash
make dev-worker     # Background task worker
make dev-beat       # Scheduler for hourly/daily syncs and digests
docker compose --profile dev up -d --build companion-agent
```

Or run the entire development stack with Docker Compose:

```bash
docker compose --profile dev up -d --build
```

---

## 🔌 Connect to Cursor or Claude Desktop

You can give Cursor, Claude Desktop, or any MCP-compatible client read-only access to selected Bins:

1. Open **Settings → Developer & Integrations → API & MCP** in the app.
2. Click **Create API key**, choose which Bins it can read, and copy the key (`srk_...`).
3. Add this to your MCP config (for example, `.cursor/mcp.json`):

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

Available tools: `list_bins`, `search_bins`, `ask_bins`, and `get_document`.

---

## 🤝 Connect External AI Agents (A2A)

- **Let other agents query Atlas:** External agents can discover capabilities at `http://localhost:8000/.well-known/agent.json` and send requests or live streams to `POST /a2a` using a scoped API key.
- **Delegate from Chat with approval:** Register an external agent in **Settings → Developer & Integrations → Agents (A2A)** (such as the bundled companion agent at `http://companion-agent:8010/.well-known/agent.json`), then pick it in Chat. When approval is required, Chat pauses and asks you to click **Approve & delegate** before sending anything out.

---

## 🔧 Technical Details

### Stack

- **Backend:** Python 3.12+, FastAPI, SQLAlchemy 2 (async), Alembic, Celery + Redis
- **Frontend:** React 19, TypeScript (strict), Vite (code-split routes & panels), TanStack Query, Zustand
- **Database:** PostgreSQL 17 with `pgvector` (partial 1536-dim HNSW cosine indexes + GIN `tsvector` full-text search)
- **Auth & Security:** Clerk JWT auth, SHA-256 hashed scoped API keys (`srk_*`), Fernet encryption for stored credentials, SSRF-hardened outbound HTTP, Redis token-bucket rate limiting, and audit logging

### Retrieval & Self-Correction Pipeline

- **Chunking:** Structure-aware splitting that preserves Markdown headings, fenced code blocks, and tables alongside metadata (`source_type`, `file_ext`, `source_name`, `section_heading`).
- **Search:** Hybrid dense (`pgvector` HNSW) + lexical (`tsvector`) retrieval fused with Reciprocal Rank Fusion (RRF), JSONB metadata filtering, and reranking.
- **Reflection (LangGraph):** `retrieval_decision` → `retrieval` → `relevance_grader` (with `query_rewriter` loop) → `answer_generator` → `hallucination_grader` (triggers `draft_reset` SSE event and regenerates if unsupported).
- **Providers:** Multi-provider `LLMRouter` supporting OpenRouter, OpenAI, Cerebras, and Ollama with retries, timeouts, and fallback chains (configured in [backend/config/config.yaml](backend/config/config.yaml)).
- **Protocols:** Streamable HTTP MCP (`2025-03-26`) at `/mcp`; A2A JSON-RPC 2.0 (`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`) at `/a2a`.

### Key Environment Variables

See [backend/.env.example](backend/.env.example) for the full list.

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` / `ALEMBIC_DATABASE_URL` | PostgreSQL 17 + `pgvector` async and migration URLs |
| `VECTOR_INDEX_BACKEND` | `pgvector` (default), `pinecone`, or `memory` |
| `OPENROUTER_API_KEY` / `OPENAI_API_KEY` | LLM and embedding provider keys |
| `REDIS_URL` / `CELERY_BROKER_URL` | Redis broker for background jobs and rate limiting |
| `CONNECTOR_ENCRYPTION_KEY` | Fernet key for encrypting connector and A2A credentials |
| `CLERK_ISSUER` / `CLERK_JWKS_URL` | Clerk JWT authentication settings |

### Repository Layout

```text
self-RAG/
├── backend/           # FastAPI API, LangGraph pipeline, MCP & A2A servers, connectors, Celery tasks, Alembic migrations
├── frontend/          # React 19 + Vite SPA (Bins, Chat, History, Settings)
├── companion-agent/   # Standalone demo A2A companion agent service
├── docs/              # Design docs, SSE contract, company RBAC policy, runbooks
├── docker-compose.yml # Postgres 17 + pgvector, Redis, Backend, Workers, Companion Agent
└── Makefile           # Setup, dev, migration, and test commands
```

### Running Tests

```bash
# Backend unit tests
make test

# Backend full suite including live PostgreSQL 17 + pgvector tests
cd backend && TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/selfrag uv run --extra dev pytest -q

# Frontend tests and production build
cd frontend && npm test && npm run build
```

---

## 📚 Docs & Contributing

- [Expansion Blueprint](docs/expansion_blueprint.md) • [Company Collaboration & Access Policy](docs/company_collaboration.md) • [SSE Streaming Contract](docs/phase5_sse_contract.md) • [Runbooks](docs/runbooks/)

Contributions are welcome! Fork the repo, create a feature branch, add tests for your changes, and run `make test` and `cd frontend && npm test && npm run build` before opening a Pull Request.

---

<div align="center">
<sub>Built on ideas from <a href="https://arxiv.org/abs/2310.11511">Self-RAG (Asai et al.)</a>, powered by LangGraph, pgvector, MCP, and A2A.</sub>
</div>
