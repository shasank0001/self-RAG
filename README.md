<div align="center">

# Self-RAG Atlas

**Your team's AI knowledge hub — accurate answers grounded in your own files, with built-in access controls and AI tool integrations.**

Upload documents, sync Notion, Google Drive, or websites, and ask questions with clickable source citations. Answers are double-checked against your files before you see them, and everything respects your personal and company permissions.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![PostgreSQL 17](https://img.shields.io/badge/PostgreSQL_17-pgvector-4169E1?logo=postgresql&logoColor=white)](https://github.com/pgvector/pgvector)
[![MCP Ready](https://img.shields.io/badge/MCP-Supported-6366F1)](https://modelcontextprotocol.io/)
[![A2A Ready](https://img.shields.io/badge/A2A-Supported-0F766E)](https://google.github.io/A2A/)

[What It Does](#what-is-self-rag-atlas) • [Features](#-features) • [Quick Start](#-quick-start) • [Cursor & Claude Setup](#-connect-to-cursor-or-claude-desktop) • [Technical Details](#-technical-details) • [Contributing](#-docs--contributing)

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
- **Pluggable Auth Out of the Box:** Ships with built-in email/password authentication (`AUTH_PROVIDER=local`) requiring zero external SaaS accounts, plus first-class support for generic **OIDC** (`AUTH_PROVIDER=oidc`) and **Clerk** (`AUTH_PROVIDER=clerk`).
- **Personal & Company Workspaces:** Keep personal Bins completely private, or collaborate in a company workspace with roles (`owner`, `admin`, `editor`, `viewer`), invitations, departments, projects, and activity logs.
- **Auto-Syncing Sources:** Connect websites/docs (via built-in crawler or sitemap), Notion workspaces, or Google Drive folders to stay up to date automatically on an hourly or daily schedule.
- **Long-Term Memory:** Remembers your preferences and working context within each workspace (never shared across workspaces, and automatically blocks secrets or passwords).
- **Scheduled Digests:** Get daily or weekly AI-written summaries of what changed across your Bins, with clickable citations and one-click Markdown export.
- **Works with Cursor & Claude (MCP):** Create a read-only API key limited to specific Bins and search or ask questions right from your code editor or AI desktop app.
- **Collaborate with Other AI Agents (A2A):** Let other agents query your knowledge base, or delegate questions from Chat to external agents with a built-in **Approve & delegate** confirmation step.

---

## 🚀 Quick Start

### Option A: One-Command Docker Compose (Recommended)

No external auth service or YAML editing required — Atlas starts PostgreSQL 17 (`pgvector`), Redis, automatic Alembic migrations, FastAPI backend, Celery worker & beat, and the production React + Nginx frontend in one command.

```bash
git clone https://github.com/shasank0001/self-RAG.git
cd self-RAG

cp .env.example .env
# Add any one provider key to .env (OPENAI_API_KEY, OPENROUTER_API_KEY, or CEREBRAS_API_KEY)
# — or skip API keys completely and run with `--profile ollama` below.

docker compose up -d --build
```

Open **[http://localhost:3000](http://localhost:3000)** and create your local account.

**Optional Docker Compose profiles:**

```bash
# Run with local Ollama (set OLLAMA_BASE_URL=http://ollama:11434 in .env)
docker compose --profile ollama up -d --build

# Include the demo A2A companion agent on http://127.0.0.1:8010
docker compose --profile companion up -d --build
```

> **Zero-YAML Provider Setup:** Just set `OPENAI_API_KEY` or `OPENROUTER_API_KEY` (or `OLLAMA_BASE_URL=http://ollama:11434`) in `.env` and both LLM and embedding providers auto-align automatically. You can also override explicitly with `LLM_PROVIDER`, `LLM_MODEL`, `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, and `EMBEDDING_DIMENSIONS` without touching `backend/config.yaml`.

### Option B: Local Bare-Metal Development

Prerequisites: **Docker & Docker Compose**, **Python 3.12+** (`uv` or `pip`), and **Node.js 20+** (`npm` or `pnpm`).

```bash
cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env

docker compose up -d postgres redis
make setup
make db-upgrade
```

Start backend and frontend in separate terminals:

```bash
make dev-backend    # API server on http://localhost:8000
make dev-frontend   # Web app on http://localhost:5173
```

Optional background workers for scheduled syncs and digests:

```bash
make dev-worker     # Background task worker
make dev-beat       # Scheduler for hourly/daily syncs and digests
```

> **Tip:** If port `5432` is already in use, start Postgres on another port with `POSTGRES_PORT=5433 docker compose up -d postgres` and update `DATABASE_URL` / `ALEMBIC_DATABASE_URL` in `backend/.env`.

### Option C: Headless Mode & `atlas` CLI (Zero Frontend Overhead)

For autonomous coding agents, CI pipelines, and MCP/A2A servers that don't need the web UI:

```bash
# Start only postgres + redis + backend + Celery workers
make headless-up
# Equivalent: docker compose -f docker-compose.headless.yml up -d --build

# Bootstrap with the bundled `atlas` CLI (from backend/)
cd backend
uv run atlas init --url http://localhost:8000
uv run atlas login --email dev@example.com --register
uv run atlas bin create "Engineering Docs" --description "RFCs and runbooks"
uv run atlas ingest ../docs --bin <BIN_ID> --wait
uv run atlas ask "How does auth work?" --bin <BIN_ID> --mode strict --json
uv run atlas key create --name "Cursor Agent" --bins <BIN_ID> --scope read,write --max-requests-per-day 500 --max-cost-usd 5.0
uv run atlas mcp config --client cursor --key srk_...
```

---

## 🔌 Connect to Cursor or Claude Desktop

You can give Cursor, Claude Desktop, or any MCP-compatible client read-only access to selected Bins:

1. Open **Settings → Developer & Integrations → API & MCP** in the app.
2. Click **Generate key**, choose which Bins it can read, and copy the key (`srk_...`).
3. Add this to your MCP config (for example, `.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "self-rag-atlas": {
      "url": "http://localhost:3000/mcp",
      "headers": {
        "Authorization": "Bearer srk_your_scoped_key_here",
        "X-Workspace-ID": "optional-company-workspace-uuid"
      }
    }
  }
}
```

*(When running bare-metal local dev without Docker Nginx, use `http://localhost:8000/mcp`.)*

Available tools: `list_bins`, `search_bins`, `ask_bins`, `get_document`, `ingest_text` (`write` scope), `append_document` (`write` scope), `list_agents`, and `delegate_to_agent` (`a2a:delegate` scope), plus MCP `resources/*` (`atlas://bins/{bin_id}/docs/{item_id}`) and `prompts/*`.

---

## 🤝 Connect External AI Agents (A2A)

- **Let other agents query Atlas:** External agents can discover capabilities at `http://localhost:8000/.well-known/agent.json` and send requests or live streams to `POST /a2a` using a scoped API key.
- **Delegate from Chat with approval:** Register an external agent in **Settings → Developer & Integrations → Agents (A2A)** (such as the bundled companion agent at `http://companion-agent:8010/.well-known/agent.json`), then pick it in Chat. When approval is required, Chat pauses and asks you to click **Approve & delegate** before sending anything out.

---

## 🔧 Technical Details

### Stack

- **Backend:** Python 3.12+, FastAPI, SQLAlchemy 2 (async), Alembic, Celery + Redis
- **Frontend:** React 19, TypeScript (strict), Vite (code-split routes & panels), TanStack Query, Zustand, Nginx reverse proxy
- **Database:** PostgreSQL 17 with `pgvector` (partial 1536-dim HNSW cosine indexes + GIN `tsvector` full-text search)
- **Auth & Security:** Pluggable `local` (scrypt + HS256 JWT), `oidc` (JWKS), and `clerk` authentication; SHA-256 hashed scoped API keys (`srk_*`); Fernet encryption for stored credentials; SSRF-hardened outbound HTTP; Redis token-bucket rate limiting; and audit logging

### Retrieval & Self-Correction Pipeline

- **Chunking:** Structure-aware splitting that preserves Markdown headings, fenced code blocks, and tables alongside metadata (`source_type`, `file_ext`, `source_name`, `section_heading`).
- **Search:** Hybrid dense (`pgvector` HNSW) + lexical (`tsvector`) retrieval fused with Reciprocal Rank Fusion (RRF), JSONB metadata filtering, and reranking.
- **Reflection (LangGraph):** `retrieval_decision` → `retrieval` → `relevance_grader` (with `query_rewriter` loop) → `answer_generator` → `hallucination_grader` (triggers `draft_reset` SSE event and regenerates if unsupported).
- **Providers:** Multi-provider `LLMRouter` supporting OpenRouter, OpenAI, Cerebras, and Ollama with retries, timeouts, and fallback chains (configurable via env vars or [backend/config.yaml](backend/config.yaml)).
- **Protocols:** Streamable HTTP MCP (`2025-03-26`) at `/mcp`; A2A JSON-RPC 2.0 (`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`) at `/a2a`.

### Key Environment Variables

See [.env.example](.env.example) and [backend/.env.example](backend/.env.example) for the full list.

| Variable | Purpose |
| --- | --- |
| `AUTH_PROVIDER` | `local` (default built-in email/password), `oidc`, or `clerk` |
| `LOCAL_AUTH_JWT_SECRET` | HS256 signing secret for local JWTs (required outside local dev) |
| `OPENROUTER_API_KEY` / `OPENAI_API_KEY` | LLM and embedding provider API keys (auto-detected if `LLM_PROVIDER` unset) |
| `LLM_PROVIDER` / `LLM_MODEL` | Optional zero-YAML override for LLM provider and model |
| `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` | Optional zero-YAML override for embedding provider, model, and `EMBEDDING_DIMENSIONS` |
| `DATABASE_URL` / `ALEMBIC_DATABASE_URL` | PostgreSQL 17 + `pgvector` async (`asyncpg`) and migration (`psycopg`) URLs |
| `VECTOR_INDEX_BACKEND` | `pgvector` (default), `pinecone`, or `memory` |
| `REDIS_URL` / `CELERY_BROKER_URL` | Redis broker for background jobs and rate limiting |
| `CONNECTOR_ENCRYPTION_KEY` | Fernet key for encrypting connector and A2A credentials at rest |
| `OIDC_ISSUER` / `OIDC_JWKS_URL` | Generic OIDC JWT verification (when `AUTH_PROVIDER=oidc`) |
| `CLERK_ISSUER` / `CLERK_JWKS_URL` | Clerk JWT authentication (when `AUTH_PROVIDER=clerk`) |

### Repository Layout

```text
self-RAG/
├── backend/           # FastAPI API, LangGraph pipeline, MCP & A2A servers, connectors, Celery tasks, Alembic migrations
├── frontend/          # React 19 + Vite SPA + Nginx production Dockerfile (Bins, Chat, History, Settings)
├── infra/docker/      # Production backend Dockerfile, Nginx config, and container entrypoints
├── companion-agent/   # Standalone demo A2A companion agent service
├── docs/              # Design docs, SSE contract, company RBAC policy, runbooks
├── docker-compose.yml # Full stack: Postgres 17 + pgvector, Redis, Backend, Workers, Frontend (+ optional Ollama & A2A peer)
└── Makefile           # Setup, dev, migration, lint, typecheck, and test commands
```

### Running Tests

```bash
# Backend lint, typecheck, and unit tests
make lint
make typecheck
make test

# Backend full suite including live PostgreSQL 17 + pgvector tests
cd backend && TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/selfrag uv run --extra dev pytest -q

# Frontend tests, typecheck, and production build
cd frontend && npm test && npm run typecheck && npm run build
```

### Running Benchmarks (Zero-Oracle Public RAG Suite)

Atlas ships a reproducible 3-slice public benchmark harness covering **RAGBench** (`techqa`/`delucionqa` grounded Q&A), **RGB** (unanswerable negative rejection), and **MultiHopRAG / QASPER** (cross-document synthesis). Scoring is strictly **zero-oracle**: retrieval (`Recall@5`, `MRR@5`) is computed against gold document IDs, RGB abstention checks refusals on unanswerable queries, and Faithfulness + ALCE Citation Precision/Recall are scored by an independent LLM-as-judge that never sees expected answers.

```bash
cd backend

# 1. Download pinned public slices (pure httpx via HuggingFace Datasets REST API)
uv run python scripts/download_eval_datasets.py --limit-per-slice 25

# 2. Run side-by-side comparison across naive_dense, selfrag_fast, selfrag_balanced, selfrag_strict
uv run python scripts/run_benchmark.py \
  --dataset data/benchmarks \
  --provider openai --model gpt-4o-mini \
  --embedding-provider openai --embedding-model text-embedding-3-small \
  --judge-provider anthropic --judge-model claude-3-5-haiku-latest \
  --output-json data/benchmarks/report.json \
  --output-md data/benchmarks/report.md

# Optional: compare with opt-in Contextual Retrieval enabled
uv run python scripts/run_benchmark.py --dataset data/benchmarks --contextual --no-judge
```

> **Note:** CI runs fast offline contract & schema smoke checks (`.github/workflows/pipeline-contract-smoke` / `phase4-evals.yml`) against the 12-case fixture in `backend/tests/evals/benchmark_smoke_fixture.json`; run the live commands above with real LLM & embedding keys to generate publishable quality metrics.

---

## 📚 Docs & Contributing

- [Expansion Blueprint](docs/expansion_blueprint.md) • [Company Collaboration & Access Policy](docs/company_collaboration.md) • [SSE Streaming Contract](docs/phase5_sse_contract.md) • [Runbooks](docs/runbooks/)
- [Contributing Guide](CONTRIBUTING.md) • [Code of Conduct](CODE_OF_CONDUCT.md) • [Security Policy](SECURITY.md) • [MIT License](LICENSE)

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a Pull Request, and report security issues privately per [SECURITY.md](SECURITY.md).

---

<div align="center">
<sub>Built on ideas from <a href="https://arxiv.org/abs/2310.11511">Self-RAG (Asai et al.)</a>, powered by LangGraph, pgvector, MCP, and A2A. Released under the <a href="LICENSE">MIT License</a>.</sub>
</div>
