from __future__ import annotations

from pathlib import Path
from typing import Protocol
from uuid import uuid4

from app.core.config import Settings, get_settings


class ObjectStore(Protocol):
    def put(self, *, source_name: str, content: bytes) -> str:
        ...

    def get(self, storage_path: str) -> bytes:
        ...

    def delete(self, storage_path: str) -> None:
        ...

    def resolve_local_path(self, storage_path: str) -> Path | None:
        ...


class LocalObjectStore:
    def __init__(self, root_dir: str) -> None:
        root = Path(root_dir)
        if not root.is_absolute():
            root = (Path.cwd() / root).resolve()
        else:
            root = root.resolve()
        self._root = root

    @property
    def root(self) -> Path:
        return self._root

    def put(self, *, source_name: str, content: bytes) -> str:
        self._root.mkdir(parents=True, exist_ok=True)
        extension = Path(source_name).suffix.lower()
        target_path = self._root / f"{uuid4()}{extension}"
        target_path.write_bytes(content)
        return str(target_path)

    def get(self, storage_path: str) -> bytes:
        path = Path(storage_path)
        if not path.is_file():
            raise FileNotFoundError(storage_path)
        return path.read_bytes()

    def delete(self, storage_path: str) -> None:
        if not storage_path:
            return
        Path(storage_path).unlink(missing_ok=True)

    def resolve_local_path(self, storage_path: str) -> Path | None:
        if not storage_path:
            return None
        path = Path(storage_path).resolve()
        if not path.is_relative_to(self._root) or not path.is_file():
            return None
        return path


def build_object_store(settings: Settings | None = None) -> ObjectStore:
    resolved = settings or get_settings()
    backend = (resolved.storage_backend or "local").strip().lower()
    if backend == "local":
        return LocalObjectStore(resolved.ingestion_storage_dir)
    raise ValueError(
        f"Unsupported STORAGE_BACKEND={resolved.storage_backend!r}. "
        "Only 'local' is currently implemented."
    )
