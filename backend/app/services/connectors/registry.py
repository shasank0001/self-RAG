from __future__ import annotations

from typing import Any

from app.core.config import Settings, get_settings
from app.models.connector import Connector, ConnectorProvider
from app.services.connectors.base import BaseConnector, ConnectorError
from app.services.connectors.gdrive import GoogleDriveConnector
from app.services.connectors.github import GitHubConnector
from app.services.connectors.local_folder import LocalFolderConnector
from app.services.connectors.notion import NotionConnector
from app.services.connectors.web_crawler import WebCrawlerConnector


def build_connector_client(
    *,
    provider: ConnectorProvider,
    config: dict[str, Any],
    credentials: dict[str, Any],
    settings: Settings | None = None,
) -> BaseConnector:
    resolved = settings or get_settings()
    if provider == ConnectorProvider.WEB:
        return WebCrawlerConnector(
            config=config,
            max_pages_limit=resolved.connector_web_max_pages,
        )
    if provider == ConnectorProvider.NOTION:
        return NotionConnector(config=config, credentials=credentials)
    if provider == ConnectorProvider.GDRIVE:
        return GoogleDriveConnector(config=config, credentials=credentials)
    if provider == ConnectorProvider.GITHUB:
        return GitHubConnector(config=config, credentials=credentials)
    if provider == ConnectorProvider.LOCAL_FOLDER:
        return LocalFolderConnector(
            config=config,
            allowed_roots_csv=resolved.local_folder_connector_roots,
        )
    raise ConnectorError(f"Unsupported connector provider: {provider}")


def build_connector_from_model(
    connector: Connector,
    *,
    credentials: dict[str, Any],
    settings: Settings | None = None,
) -> BaseConnector:
    return build_connector_client(
        provider=connector.provider,
        config=connector.config_json or {},
        credentials=credentials,
        settings=settings,
    )
