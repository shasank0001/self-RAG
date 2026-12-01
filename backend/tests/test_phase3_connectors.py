from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.fernet import Fernet

from app.core.config import Settings
from app.core.crypto import (
    CredentialCipherError,
    build_key_hint,
    decrypt_secret_payload,
    encrypt_secret_payload,
)
from app.models.bin import Bin
from app.models.connector import (
    Connector,
    ConnectorProvider,
    ConnectorSchedule,
    SyncRun,
    SyncRunStatus,
    SyncTrigger,
)
from app.models.ingestion_job import IngestionJob
from app.models.item import Item, ItemSourceType
from app.models.item_version import ItemVersion
from app.services.connectors.base import ConnectorError, ExternalDocument, FetchResult
from app.services.connectors.gdrive import GoogleDriveConnector
from app.services.connectors.notion import NotionConnector, notion_blocks_to_markdown
from app.services.connectors.sync_engine import find_due_connector_ids, run_connector_sync
from app.services.connectors.web_crawler import (
    WebCrawlerConnector,
    html_to_markdown,
    validate_public_http_url,
)
from app.services.ingestion.vector_index import InMemoryVectorIndex, VectorPayload
from app.worker.celery_app import celery_app


def test_credential_encryption_roundtrip_and_prod_fail_closed() -> None:
    key = Fernet.generate_key().decode("ascii")
    payload = {"token": "secret_notion_1234567890"}
    encrypted = encrypt_secret_payload(payload, key=key)
    assert "secret_notion" not in encrypted
    assert decrypt_secret_payload(encrypted, key=key) == payload
    assert build_key_hint(payload) == "••••7890"

    other_key = Fernet.generate_key().decode("ascii")
    with pytest.raises(CredentialCipherError):
        decrypt_secret_payload(encrypted, key=other_key)

    prod_settings = Settings(APP_ENV="production", CONNECTOR_ENCRYPTION_KEY="")
    with pytest.raises(CredentialCipherError):
        encrypt_secret_payload(payload, settings=prod_settings)


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://localhost:8000/admin",
        "http://127.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/secret",
        "http://100.64.0.1/cgnat",
        "http://192.168.1.10/router",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://service.local/api",
    ],
)
def test_web_crawler_blocks_ssrf_targets(bad_url: str) -> None:
    with pytest.raises(ConnectorError):
        validate_public_http_url(bad_url, resolve_dns=False)


def test_html_to_markdown_preserves_headings_code_and_tables() -> None:
    html = """
    <html>
      <head><title>Deploy Runbook</title></head>
      <body>
        <nav>Skip navigation</nav>
        <main>
          <h1>Deploy Runbook</h1>
          <h2>Pre-flight Checks</h2>
          <p>Always verify migrations before rollout.</p>
          <pre><code>make db-upgrade</code></pre>
          <table>
            <tr><th>Stage</th><th>Owner</th></tr>
            <tr><td>Canary</td><td>SRE</td></tr>
          </table>
        </main>
        <footer>Skip footer</footer>
      </body>
    </html>
    """
    title, md = html_to_markdown(html)
    assert title == "Deploy Runbook"
    assert "Skip navigation" not in md
    assert "Skip footer" not in md
    assert "# Deploy Runbook" in md
    assert "## Pre-flight Checks" in md
    assert "```\nmake db-upgrade\n```" in md
    assert "| Stage | Owner |" in md
    assert "| Canary | SRE |" in md


@pytest.mark.asyncio
async def test_web_crawler_crawl_incremental_and_tombstone_detection(monkeypatch) -> None:
    pages: dict[str, str] = {
        "https://docs.example.com/": (
            "<html><head><title>Docs Home</title></head><body><main>"
            "<h1>Home</h1><a href='/guide'>Guide</a><a href='https://other.example.org/out'>External</a>"
            "</main></body></html>"
        ),
        "https://docs.example.com/guide": (
            "<html><head><title>Guide</title></head><body><main>"
            "<h1>Guide</h1><p>Version 1 content.</p>"
            "</main></body></html>"
        ),
    }

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str, **_kwargs):
            if url in pages:
                return httpx.Response(200, text=pages[url], headers={"content-type": "text/html"})
            return httpx.Response(404, text="not found")

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    crawler = WebCrawlerConnector(
        config={"url": "https://docs.example.com/", "mode": "crawl", "max_pages": 10},
        resolve_dns=False,
    )
    first = await crawler.fetch_changes(cursor=None)
    assert len(first.documents) == 2
    assert {doc.external_id for doc in first.documents} == {
        "https://docs.example.com/",
        "https://docs.example.com/guide",
    }
    assert first.deleted_external_ids == []

    # Second run: unchanged home, removed /guide link -> /guide becomes a tombstone deletion.
    pages["https://docs.example.com/"] = (
        "<html><head><title>Docs Home</title></head><body><main>"
        "<h1>Home</h1><p>Updated home without guide link.</p>"
        "</main></body></html>"
    )
    second = await crawler.fetch_changes(cursor=first.next_cursor)
    assert [doc.external_id for doc in second.documents] == ["https://docs.example.com/"]
    assert second.deleted_external_ids == ["https://docs.example.com/guide"]


@pytest.mark.asyncio
async def test_notion_connector_blocks_incremental_and_rate_limit(monkeypatch) -> None:
    blocks = [
        {"type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "Incident Steps"}]}},
        {"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [{"plain_text": "Page on-call"}]}},
        {"type": "code", "code": {"language": "bash", "rich_text": [{"plain_text": "kubectl rollout undo"}]}},
    ]
    md = notion_blocks_to_markdown(blocks, page_title="Failover SOP")
    assert "# Failover SOP" in md
    assert "## Incident Steps" in md
    assert "- Page on-call" in md
    assert "```bash\nkubectl rollout undo\n```" in md

    class FakeNotionClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method: str, url: str, **_kwargs):
            if url.endswith("/search"):
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "id": "page-active",
                                "last_edited_time": "2026-12-01T12:00:00.000Z",
                                "url": "https://notion.so/page-active",
                                "archived": False,
                                "properties": {
                                    "title": {"type": "title", "title": [{"plain_text": "Failover SOP"}]}
                                },
                            },
                            {
                                "id": "page-archived",
                                "last_edited_time": "2026-12-01T11:30:00.000Z",
                                "archived": True,
                                "properties": {},
                            },
                            {
                                "id": "page-old",
                                "last_edited_time": "2026-12-01T09:00:00.000Z",
                                "archived": False,
                                "properties": {},
                            },
                        ],
                        "has_more": False,
                    },
                )
            if "/blocks/page-active/children" in url:
                return httpx.Response(200, json={"results": blocks, "has_more": False})
            return httpx.Response(404, json={})

    monkeypatch.setattr(httpx, "AsyncClient", FakeNotionClient)

    connector = NotionConnector(config={}, credentials={"token": "secret_notion_abc"})
    result = await connector.fetch_changes(cursor="2026-12-01T10:00:00+00:00")
    assert [doc.external_id for doc in result.documents] == ["page-active"]
    assert result.deleted_external_ids == ["page-archived"]
    assert result.next_cursor is not None

    # Verify HTTP 429 raises retriable ConnectorError with retry_after_seconds.
    class RateLimitedClient(FakeNotionClient):
        async def request(self, method: str, url: str, **_kwargs):
            return httpx.Response(429, headers={"Retry-After": "45"}, json={"message": "rate_limited"})

    monkeypatch.setattr(httpx, "AsyncClient", RateLimitedClient)
    with pytest.raises(ConnectorError) as exc_info:
        await connector.fetch_changes(cursor=None)
    assert exc_info.value.retriable is True
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after_seconds == 45


@pytest.mark.asyncio
async def test_gdrive_connector_initial_and_incremental_changes(monkeypatch) -> None:
    class FakeDriveClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method: str, url: str, params=None, **_kwargs):
            if url.endswith("/changes/startPageToken"):
                return httpx.Response(200, json={"startPageToken": "tok-100"})
            if url.endswith("/files"):
                return httpx.Response(
                    200,
                    json={
                        "files": [
                            {
                                "id": "doc-1",
                                "name": "Architecture RFC",
                                "mimeType": "application/vnd.google-apps.document",
                                "modifiedTime": "2026-12-01T10:00:00Z",
                                "webViewLink": "https://docs.google.com/document/d/doc-1",
                            }
                        ]
                    },
                )
            if url.endswith("/files/doc-1/export"):
                return httpx.Response(200, text="# Architecture RFC\n\nPgvector hybrid search design.")
            if url.endswith("/changes"):
                return httpx.Response(
                    200,
                    json={
                        "newStartPageToken": "tok-101",
                        "changes": [
                            {"fileId": "doc-1", "removed": True},
                            {
                                "fileId": "doc-2",
                                "removed": False,
                                "file": {
                                    "id": "doc-2",
                                    "name": "notes.txt",
                                    "mimeType": "text/plain",
                                    "modifiedTime": "2026-12-01T11:00:00Z",
                                    "trashed": False,
                                },
                            },
                        ],
                    },
                )
            if url.endswith("/files/doc-2"):
                return httpx.Response(200, content=b"Fresh Drive note.")
            return httpx.Response(404, json={})

    monkeypatch.setattr(httpx, "AsyncClient", FakeDriveClient)
    connector = GoogleDriveConnector(config={}, credentials={"access_token": "ya29.fake"})

    initial = await connector.fetch_changes(cursor=None)
    assert initial.next_cursor == "tok-100"
    assert len(initial.documents) == 1
    assert initial.documents[0].source_name == "Architecture RFC.md"
    assert initial.documents[0].source_type == ItemSourceType.GDRIVE

    delta = await connector.fetch_changes(cursor="tok-100")
    assert delta.next_cursor == "tok-101"
    assert delta.deleted_external_ids == ["doc-1"]
    assert [d.external_id for d in delta.documents] == ["doc-2"]


class _FakeSyncSession:
    """In-memory AsyncSession stand-in for deterministic delta sync unit tests."""

    def __init__(self, connector: Connector, target_bin: Bin) -> None:
        self.connector = connector
        self.target_bin = target_bin
        self.items: list[Item] = []
        self.versions: list[ItemVersion] = []
        self.jobs: list[IngestionJob] = []
        self.runs: list[SyncRun] = []
        self.commits = 0

    def add(self, obj: object) -> None:
        if isinstance(obj, Item):
            if obj.id is None:
                obj.id = uuid4()
            self.items.append(obj)
        elif isinstance(obj, ItemVersion):
            self.versions.append(obj)
        elif isinstance(obj, IngestionJob):
            self.jobs.append(obj)
        elif isinstance(obj, SyncRun):
            if obj.id is None:
                obj.id = uuid4()
            self.runs.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def scalar(self, stmt):
        sql = str(stmt)
        if "FROM connectors" in sql:
            return self.connector
        if "FROM bins" in sql:
            return self.target_bin
        if "FROM sync_runs" in sql:
            return self.runs[-1] if self.runs else None
        return None

    async def scalars(self, stmt):
        sql = str(stmt)
        if "FROM items" in sql:
            return list(self.items)
        if "FROM connectors" in sql:
            return [self.connector]
        return []


class _ScriptedConnector:
    def __init__(self, results: list[FetchResult]) -> None:
        self._results = list(results)

    async def validate_credentials(self) -> None:
        return None

    async def fetch_changes(self, cursor: str | None = None) -> FetchResult:
        _ = cursor
        return self._results.pop(0)


@pytest.mark.asyncio
async def test_sync_engine_delta_add_skip_update_and_tombstone() -> None:
    user_id = uuid4()
    bin_id = uuid4()
    connector_id = uuid4()

    target_bin = Bin(
        id=bin_id,
        user_id=user_id,
        title="Engineering Docs",
        vector_namespace=f"bin_{bin_id.hex}",
    )
    connector = Connector(
        id=connector_id,
        bin_id=bin_id,
        created_by=user_id,
        provider=ConnectorProvider.WEB,
        name="Docs Crawl",
        config_json={"url": "https://docs.example.com"},
        sync_schedule=ConnectorSchedule.HOURLY,
        enabled=True,
    )
    connector.bin = target_bin
    connector.credential = None

    session = _FakeSyncSession(connector, target_bin)
    vector_index = InMemoryVectorIndex()

    doc_a_v1 = ExternalDocument(
        external_id="https://docs.example.com/a",
        source_name="a.md",
        source_type=ItemSourceType.WEB,
        raw_text="# Doc A\nInitial text.",
        external_url="https://docs.example.com/a",
    )
    doc_b_v1 = ExternalDocument(
        external_id="https://docs.example.com/b",
        source_name="b.md",
        source_type=ItemSourceType.WEB,
        raw_text="# Doc B\nTo be deleted.",
        external_url="https://docs.example.com/b",
    )
    doc_a_v2 = ExternalDocument(
        external_id="https://docs.example.com/a",
        source_name="a.md",
        source_type=ItemSourceType.WEB,
        raw_text="# Doc A\nUpdated v2 text.",
        external_url="https://docs.example.com/a",
    )
    doc_c_v1 = ExternalDocument(
        external_id="https://docs.example.com/c",
        source_name="c.md",
        source_type=ItemSourceType.WEB,
        raw_text="# Doc C\nUnchanged on run 2.",
        external_url="https://docs.example.com/c",
    )

    scripted = _ScriptedConnector(
        [
            FetchResult(documents=[doc_a_v1, doc_b_v1, doc_c_v1], deleted_external_ids=[], next_cursor="c1"),
            FetchResult(
                documents=[doc_a_v2, doc_c_v1],
                deleted_external_ids=["https://docs.example.com/b"],
                next_cursor="c2",
            ),
        ]
    )

    run1 = await run_connector_sync(
        session,  # type: ignore[arg-type]
        connector_id=connector_id,
        trigger=SyncTrigger.MANUAL,
        connector_override=scripted,
        vector_index=vector_index,
        schedule_ingestion=False,
    )
    assert run1.status == SyncRunStatus.SUCCEEDED
    assert run1.items_added == 3
    assert run1.items_updated == 0
    assert run1.items_deleted == 0
    assert connector.sync_cursor == "c1"
    assert len(session.jobs) == 3

    # Seed vectors for doc_b so we can verify tombstone cleanup purges its vectors.
    item_b = next(item for item in session.items if item.external_id == "https://docs.example.com/b")
    await vector_index.upsert(
        namespace=target_bin.vector_namespace,
        vectors=[VectorPayload(id="chunk-b-1", values=[1.0, 0.0], metadata={"item_id": str(item_b.id), "text": "b"})],
    )
    before_hits = await vector_index.query(namespace=target_bin.vector_namespace, vector=[1.0, 0.0], top_k=5)
    assert len(before_hits) == 1

    run2 = await run_connector_sync(
        session,  # type: ignore[arg-type]
        connector_id=connector_id,
        trigger=SyncTrigger.SCHEDULED,
        connector_override=scripted,
        vector_index=vector_index,
        schedule_ingestion=False,
    )
    assert run2.status == SyncRunStatus.SUCCEEDED
    assert run2.items_added == 0
    assert run2.items_updated == 1
    assert run2.items_skipped == 1
    assert run2.items_deleted == 1
    assert connector.sync_cursor == "c2"

    item_a = next(item for item in session.items if item.external_id == "https://docs.example.com/a")
    assert item_a.current_version == 2
    assert item_b.deleted_at is not None
    after_hits = await vector_index.query(namespace=target_bin.vector_namespace, vector=[1.0, 0.0], top_k=5)
    assert after_hits == []


@pytest.mark.asyncio
async def test_find_due_connector_ids_respects_schedule_and_last_sync() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    c_hourly_due = SimpleNamespace(
        id=uuid4(),
        enabled=True,
        sync_schedule=ConnectorSchedule.HOURLY,
        last_synced_at=now - timedelta(hours=2),
        last_sync_status="succeeded",
    )
    c_hourly_running = SimpleNamespace(
        id=uuid4(),
        enabled=True,
        sync_schedule=ConnectorSchedule.HOURLY,
        last_synced_at=now - timedelta(hours=3),
        last_sync_status="running",
    )
    c_hourly_recent = SimpleNamespace(
        id=uuid4(),
        enabled=True,
        sync_schedule=ConnectorSchedule.HOURLY,
        last_synced_at=now - timedelta(minutes=15),
        last_sync_status="succeeded",
    )
    c_daily_never = SimpleNamespace(
        id=uuid4(),
        enabled=True,
        sync_schedule=ConnectorSchedule.DAILY,
        last_synced_at=None,
        last_sync_status=None,
    )

    class FakeSession:
        async def scalars(self, _stmt):
            return [c_hourly_due, c_hourly_running, c_hourly_recent, c_daily_never]

    due = await find_due_connector_ids(FakeSession(), now=now)  # type: ignore[arg-type]
    assert due == [c_hourly_due.id, c_daily_never.id]


def test_celery_connector_routes_and_beat_schedule() -> None:
    routes = celery_app.conf.task_routes
    assert routes["app.worker.tasks.sync_connector_task"] == {"queue": "connectors"}
    assert routes["app.worker.tasks.schedule_due_connector_syncs"] == {"queue": "connectors"}
    assert "schedule-due-connector-syncs" in celery_app.conf.beat_schedule


def test_connectors_api_create_rejects_ssrf_and_hides_secrets(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app.api.v1.routes import connectors as connector_routes
    from app.auth.dependencies import get_current_user
    from app.db.session import get_db_session
    from app.main import create_app
    from app.models.connector import ConnectorCredential
    from app.models.user import User

    user = User(id=uuid4(), clerk_user_id="user_conn_api", email="conn@example.com")
    bin_id = uuid4()
    target_bin = Bin(id=bin_id, user_id=user.id, title="Runbooks", vector_namespace="ns_runbooks", workspace_id=None)

    stored: list[object] = []

    class FakeRouteSession:
        def add(self, obj: object) -> None:
            if getattr(obj, "id", None) is None and hasattr(obj, "id"):
                obj.id = uuid4()
            stored.append(obj)

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def fake_require_bin_access(*_args, **_kwargs):
        return target_bin

    monkeypatch.setattr(connector_routes, "require_bin_access", fake_require_bin_access)

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    async def override_db():
        yield FakeRouteSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # SSRF URL must be rejected cleanly with 400.
        bad = client.post(
            "/api/v1/connectors",
            json={
                "bin_id": str(bin_id),
                "provider": "web",
                "name": "Local Metadata",
                "config": {"url": "http://169.254.169.254/latest/meta-data/"},
            },
        )
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "invalid_connector_url"

        # Notion connector encrypts credentials and never returns raw token in JSON.
        good = client.post(
            "/api/v1/connectors",
            json={
                "bin_id": str(bin_id),
                "provider": "notion",
                "name": "Engineering Wiki",
                "config": {"max_pages": 20},
                "credentials": {"token": "ntn_super_secret_token_9876"},
                "sync_schedule": "daily",
            },
        )
        assert good.status_code == 201
        body = good.json()
        assert body["provider"] == "notion"
        assert body["has_credentials"] is True
        assert body["key_hint"] == "••••9876"
        assert "ntn_super_secret" not in good.text

        creds = [obj for obj in stored if isinstance(obj, ConnectorCredential)]
        assert len(creds) == 1
        assert "ntn_super_secret" not in creds[0].encrypted_payload


@pytest.mark.asyncio
async def test_web_crawler_blocks_ssrf_redirect_hop(monkeypatch) -> None:
    class RedirectingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str, **_kwargs):
            if url == "https://docs.example.com/start":
                return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
            raise AssertionError(f"Should never fetch internal redirect target: {url}")

    monkeypatch.setattr(httpx, "AsyncClient", RedirectingClient)
    crawler = WebCrawlerConnector(config={"url": "https://docs.example.com/start", "mode": "single"}, resolve_dns=False)
    with pytest.raises(ConnectorError, match="non-global|private|loopback"):
        await crawler.fetch_changes()


def test_connectors_api_workspace_audit_and_cross_workspace_isolation(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app.api.v1.routes import connectors as connector_routes
    from app.auth.dependencies import get_current_user
    from app.db.session import get_db_session
    from app.main import create_app
    from app.models.user import User
    from app.models.workspace import WorkspaceAuditEvent

    user = User(id=uuid4(), clerk_user_id="user_ws_conn", email="ws@example.com")
    workspace_id = uuid4()
    bin_id = uuid4()
    company_bin = Bin(
        id=bin_id,
        user_id=user.id,
        title="Company Docs",
        vector_namespace="ns_company",
        workspace_id=workspace_id,
    )
    stored: list[object] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if getattr(obj, "id", None) is None and hasattr(obj, "id"):
                obj.id = uuid4()
            stored.append(obj)

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def fake_require_bin_access(*_args, **_kwargs):
        return company_bin

    monkeypatch.setattr(connector_routes, "require_bin_access", fake_require_bin_access)
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # Personal mode (no X-Workspace-ID) must not create connector on a company workspace bin.
        blocked = client.post(
            "/api/v1/connectors",
            json={
                "bin_id": str(bin_id),
                "provider": "web",
                "name": "Cross-workspace attempt",
                "config": {"url": "https://docs.example.com"},
            },
        )
        assert blocked.status_code == 403

        # Matching X-Workspace-ID succeeds and records WorkspaceAuditEvent cleanly.
        ok = client.post(
            "/api/v1/connectors",
            headers={"X-Workspace-ID": str(workspace_id)},
            json={
                "bin_id": str(bin_id),
                "provider": "web",
                "name": "Company Docs Crawl",
                "config": {"url": "https://docs.example.com"},
            },
        )
        assert ok.status_code == 201
        audits = [obj for obj in stored if isinstance(obj, WorkspaceAuditEvent)]
        assert len(audits) == 1
        assert audits[0].action == "connector.created"
        assert audits[0].details["provider"] == "web"


def test_connector_text_items_load_without_storage_path_and_preserve_code_indent() -> None:
    from app.services.ingestion.parsers import normalize_text
    from app.services.ingestion.service import _load_file_bytes

    web_item = Item(
        id=uuid4(),
        user_id=uuid4(),
        bin_id=uuid4(),
        source_type=ItemSourceType.WEB,
        source_name="guide.md",
        raw_text="# Guide\n\n```python\ndef foo():\n    return 42\n```",
        storage_path=None,
    )
    assert _load_file_bytes(web_item) is None
    normalized = normalize_text(web_item.raw_text or "")
    assert "    return 42" in normalized


