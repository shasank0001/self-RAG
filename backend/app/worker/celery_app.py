from __future__ import annotations

from celery import Celery

from app.core.config import get_settings


def create_celery_app() -> Celery:
    settings = get_settings()
    broker_url = settings.resolved_celery_broker_url or "redis://localhost:6379/0"
    result_backend = settings.resolved_celery_result_backend or broker_url

    app = Celery(
        "selfrag",
        broker=broker_url,
        backend=result_backend,
        include=["app.worker.tasks"],
    )
    app.conf.update(
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_default_queue="default",
        task_routes={
            "app.worker.tasks.process_ingestion_job": {"queue": "ingestion"},
            "app.worker.tasks.recover_abandoned_ingestion_jobs": {"queue": "ingestion"},
            "app.worker.tasks.sync_connector_task": {"queue": "connectors"},
            "app.worker.tasks.schedule_due_connector_syncs": {"queue": "connectors"},
            "app.worker.tasks.run_digest_task": {"queue": "digests"},
            "app.worker.tasks.schedule_due_digests": {"queue": "digests"},
            "app.worker.tasks.extract_turn_memories_task": {"queue": "default"},
        },
        beat_schedule={
            "recover-abandoned-ingestion-jobs": {
                "task": "app.worker.tasks.recover_abandoned_ingestion_jobs",
                "schedule": 60.0,
            },
            "schedule-due-connector-syncs": {
                "task": "app.worker.tasks.schedule_due_connector_syncs",
                "schedule": float(settings.connector_sync_poll_minutes * 60),
            },
            "schedule-due-digests": {
                "task": "app.worker.tasks.schedule_due_digests",
                "schedule": 1800.0,
            },
        },
    )
    return app


celery_app = create_celery_app()
