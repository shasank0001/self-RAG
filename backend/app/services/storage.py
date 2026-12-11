from __future__ import annotations

import asyncio
from pathlib import Path
import re
from typing import Protocol
from uuid import uuid4

from app.core.config import Settings, get_settings

_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,16}$")


class ObjectStore(Protocol):
    def put(self, *, source_name: str, content: bytes) -> str:
        ...

    def get(self, storage_path: str) -> bytes:
        ...

    def delete(self, storage_path: str) -> None:
        ...

    async def put_async(self, *, source_name: str, content: bytes) -> str:
        ...

    async def get_async(self, storage_path: str) -> bytes:
        ...

    async def delete_async(self, storage_path: str) -> None:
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

    def _validated_path(self, storage_path: str) -> Path:
        if not storage_path:
            raise ValueError("Storage path must not be empty")
        path = Path(storage_path).resolve()
        if not path.is_relative_to(self._root):
            raise ValueError(f"Storage path escapes object store root: {storage_path!r}")
        return path

    def put(self, *, source_name: str, content: bytes) -> str:
        self._root.mkdir(parents=True, exist_ok=True)
        raw_ext = Path(source_name).suffix.lower()
        extension = raw_ext if _SAFE_EXT_RE.match(raw_ext) else ""
        target_path = (self._root / f"{uuid4()}{extension}").resolve()
        if not target_path.is_relative_to(self._root):
            raise ValueError("Computed storage path escapes object store root")
        target_path.write_bytes(content)
        return str(target_path)

    def get(self, storage_path: str) -> bytes:
        path = self._validated_path(storage_path)
        if not path.is_file():
            raise FileNotFoundError(storage_path)
        return path.read_bytes()

    def delete(self, storage_path: str) -> None:
        if not storage_path:
            return
        path = self._validated_path(storage_path)
        path.unlink(missing_ok=True)

    async def put_async(self, *, source_name: str, content: bytes) -> str:
        return await asyncio.to_thread(self.put, source_name=source_name, content=content)

    async def get_async(self, storage_path: str) -> bytes:
        return await asyncio.to_thread(self.get, storage_path)

    async def delete_async(self, storage_path: str) -> None:
        await asyncio.to_thread(self.delete, storage_path)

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
