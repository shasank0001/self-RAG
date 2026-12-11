# Contributing to Self-RAG Atlas

Thank you for your interest in contributing to **Self-RAG Atlas**! Every pull request, bug report, documentation fix, and feature proposal helps make the project better.

Please read our [Code of Conduct](CODE_OF_CONDUCT.md) before participating.

## Ways to Contribute

- **Report bugs** using the [Bug Report](.github/ISSUE_TEMPLATE/bug_report.yml) template.
- **Suggest enhancements** using the [Feature Request](.github/ISSUE_TEMPLATE/feature_request.yml) template.
- **Improve documentation** in `README.md` or `docs/`.
- **Submit code changes** with tests via a Pull Request.

## Development Setup

### Option 1: Docker Compose (Fastest)

```bash
cp .env.example .env
# Add OPENAI_API_KEY, OPENROUTER_API_KEY, or run with --profile ollama
docker compose up -d --build
```

- Web UI: `http://localhost:3000`
- Backend API: `http://localhost:8000`

### Option 2: Local Dev (Backend + Frontend)

Prerequisites: Python 3.12+ (`uv`), Node.js 20+ (`npm`/`pnpm`), Docker (for Postgres 17 + pgvector and Redis).

```bash
cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env
docker compose up -d postgres redis
make setup
make db-upgrade
```

Run backend and frontend in separate terminals:

```bash
make dev-backend
make dev-frontend
```

## Coding Standards

See [AGENTS.md](AGENTS.md) for detailed repository conventions. In summary:

- **Backend (Python 3.12 / FastAPI / SQLAlchemy 2):**
  - Type-annotate all new and modified code (`mypy` clean).
  - Keep route handlers thin and place business logic in `backend/app/services/`.
  - Keep Alembic migrations reversible (`upgrade()` and `downgrade()`) and never edit already-merged migrations.
  - Never log secrets, API keys, tokens, or raw private document content.
- **Frontend (React 19 / TypeScript strict / Vite):**
  - Keep strict TypeScript passing (`npm run typecheck`).
  - Centralize HTTP access in `frontend/src/lib/api/client.ts`.
  - Reuse design tokens in `frontend/src/styles.css` and keep desktop/mobile responsive layouts clean.

## Required Checks Before Opening a PR

Run these locally before submitting your pull request:

```bash
# Backend lint, typecheck, and tests
make lint
make typecheck
make test

# Frontend tests, typecheck, and production build
cd frontend && npm test && npm run typecheck && npm run build
```

If your changes touch database schemas or Postgres/pgvector queries, also run database integration tests against a migrated PostgreSQL 17 + pgvector instance:

```bash
cd backend && TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/selfrag uv run --extra dev pytest -q
```

## Pull Request Process

1. Fork the repository and create a descriptive branch (`feat/...`, `fix/...`, `docs/...`).
2. Keep diffs focused and scoped to a single change.
3. Add or update unit/integration tests covering your changes.
4. Fill out the [Pull Request Template](.github/pull_request_template.md).
5. Ensure all GitHub Actions CI and security checks pass.
