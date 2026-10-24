import pytest
from sqlalchemy import create_engine

from app.core.config import Settings


@pytest.mark.parametrize(
    "url",
    [
        None,
        "postgresql://postgres:postgres@localhost:5432/selfrag",
        "postgres://postgres:postgres@localhost:5432/selfrag",
        "postgresql+psycopg://postgres:postgres@localhost:5432/selfrag",
    ],
)
def test_migration_url_uses_installed_driver_without_connecting(url: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALEMBIC_DATABASE_URL", raising=False)
    values = {} if url is None else {"ALEMBIC_DATABASE_URL": url}
    settings = Settings(_env_file=None, **values)
    engine = create_engine(settings.alembic_database_url)
    try:
        assert engine.dialect.driver == "psycopg"
    finally:
        engine.dispose()
