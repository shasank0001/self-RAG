from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.middleware.rate_limit import RateLimitMiddleware, close_rate_limit_redis
from app.api.middleware.request_context import RequestContextMiddleware
from app.a2a.server import router as a2a_router
from app.api.dependencies.security import BodySizeLimitMiddleware
from app.api.v1.routes.a2a_peers import router as a2a_peers_router
from app.api.v1.routes.ai_settings import router as ai_settings_router
from app.api.v1.routes.api_keys import router as api_keys_router
from app.api.v1.routes.auth import router as auth_router
from app.api.v1.routes.bins import router as bins_router
from app.api.v1.routes.connectors import router as connectors_router
from app.api.v1.routes.digests import router as digests_router
from app.api.v1.routes.documents import router as documents_router
from app.api.v1.routes.chat import router as chat_router, shutdown_chat_streams
from app.api.v1.routes.health import router as health_router
from app.api.v1.routes.ingestion import router as ingestion_router
from app.api.v1.routes.memories import router as memories_router
from app.api.v1.routes.messages import router as messages_router
from app.api.v1.routes.observability import router as observability_router
from app.api.v1.routes.sessions import router as sessions_router
from app.api.v1.routes.webhooks import router as webhooks_router
from app.api.v1.routes.workspaces import router as workspaces_router
from app.core.config import Settings, get_settings
from app.core.errors import register_error_handlers
from app.core.http_client import close_http_client
from app.core.logging import setup_logging
from app.core.tracing import setup_tracing
from app.db.session import engine
from app.mcp.server import router as mcp_router
from app.observability.metrics import get_metrics_router
from app.services.connectors.sync_engine import shutdown_connector_syncs
from app.services.digests import shutdown_digest_tasks
from app.services.ingestion.worker import recover_ingestion_worker, schedule_ingestion_worker, shutdown_ingestion_worker
from app.services.memory_service import shutdown_memory_tasks


@asynccontextmanager
async def lifespan(_: FastAPI):
    await recover_ingestion_worker()
    await schedule_ingestion_worker()
    try:
        yield
    finally:
        await shutdown_chat_streams()
        await shutdown_connector_syncs()
        await shutdown_digest_tasks()
        await shutdown_memory_tasks()
        await shutdown_ingestion_worker()
        await close_rate_limit_redis()
        await close_http_client()
        await engine.dispose()


def _resolve_cors_origins(settings: Settings) -> list[str]:
    configured = [origin.strip() for origin in settings.cors_allowed_origins.split(",") if origin.strip()]
    if configured:
        return configured

    # Local development defaults for Docker Compose frontend, Vite, and localhost aliases.
    origins: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    for port in range(5173, 5181):
        origins.append(f"http://localhost:{port}")
        origins.append(f"http://127.0.0.1:{port}")
    return origins


def create_app() -> FastAPI:
    settings = get_settings()
    setup_logging(settings)

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.add_middleware(BodySizeLimitMiddleware, settings=settings)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(RateLimitMiddleware, settings=settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_resolve_cors_origins(settings),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )
    register_error_handlers(app)
    setup_tracing(app, settings)

    api_v1 = APIRouter(prefix="/api/v1")
    api_v1.include_router(health_router)
    api_v1.include_router(auth_router)
    api_v1.include_router(api_keys_router)
    api_v1.include_router(ai_settings_router)
    api_v1.include_router(a2a_peers_router)
    api_v1.include_router(bins_router)
    api_v1.include_router(connectors_router)
    api_v1.include_router(digests_router)
    api_v1.include_router(documents_router)
    api_v1.include_router(memories_router)
    api_v1.include_router(workspaces_router)
    api_v1.include_router(ingestion_router)
    api_v1.include_router(sessions_router)
    api_v1.include_router(messages_router)
    api_v1.include_router(chat_router)
    api_v1.include_router(observability_router)
    app.include_router(api_v1)
    app.include_router(mcp_router)
    app.include_router(a2a_router)
    app.include_router(webhooks_router)
    if settings.prometheus_enabled:
        app.include_router(get_metrics_router())

    return app


app = create_app()
