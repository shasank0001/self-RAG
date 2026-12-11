.PHONY: setup setup-backend setup-frontend dev-backend dev-worker dev-beat dev-frontend headless-up headless-down test lint typecheck db-revision db-upgrade db-downgrade

setup: setup-backend setup-frontend

setup-backend:
	cd backend && if command -v uv >/dev/null 2>&1; then uv venv && uv sync --extra dev; else python3 -m pip install -e ".[dev]"; fi

setup-frontend:
	cd frontend && if command -v pnpm >/dev/null 2>&1; then pnpm install; else npm install; fi

dev-backend:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000; else python3 -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8000; fi

dev-worker:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run celery -A app.worker.celery_app:celery_app worker --loglevel=info -Q default,ingestion,connectors,digests; else python3 -m celery -A app.worker.celery_app:celery_app worker --loglevel=info -Q default,ingestion,connectors,digests; fi

dev-beat:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run celery -A app.worker.celery_app:celery_app beat --loglevel=info; else python3 -m celery -A app.worker.celery_app:celery_app beat --loglevel=info; fi

dev-frontend:
	cd frontend && if command -v pnpm >/dev/null 2>&1; then pnpm dev; else npm run dev; fi

headless-up:
	docker compose -f docker-compose.headless.yml up -d --build

headless-down:
	docker compose -f docker-compose.headless.yml down

db-revision:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run alembic revision --autogenerate -m "$(m)"; else python3 -m alembic revision --autogenerate -m "$(m)"; fi

db-upgrade:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run alembic upgrade head; else python3 -m alembic upgrade head; fi

db-downgrade:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run alembic downgrade -1; else python3 -m alembic downgrade -1; fi

test:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run --extra dev pytest; else python3 -m pytest; fi

lint:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run --extra dev ruff check app/; else python3 -m ruff check app/; fi

typecheck:
	cd backend && if command -v uv >/dev/null 2>&1; then uv run --extra dev mypy app/; else python3 -m mypy app/; fi
