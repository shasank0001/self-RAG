from __future__ import annotations

import asyncio
import importlib
from pathlib import Path, PurePosixPath
import re
from typing import Any, Protocol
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


def _safe_extension(source_name: str) -> str:
    raw_ext = Path(source_name).suffix.lower()
    return raw_ext if _SAFE_EXT_RE.match(raw_ext) else ""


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
        candidate = Path(storage_path)
        if candidate.is_absolute():
            path = candidate.resolve()
        else:
            path = (self._root / candidate).resolve()
        if not path.is_relative_to(self._root):
            raise ValueError(f"Storage path escapes object store root: {storage_path!r}")
        return path

    def put(self, *, source_name: str, content: bytes) -> str:
        self._root.mkdir(parents=True, exist_ok=True)
        extension = _safe_extension(source_name)
        relative_key = f"{uuid4()}{extension}"
        target_path = (self._root / relative_key).resolve()
        if not target_path.is_relative_to(self._root):
            raise ValueError("Computed storage path escapes object store root")
        target_path.write_bytes(content)
        return relative_key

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
        try:
            path = self._validated_path(storage_path)
        except ValueError:
            return None
        if not path.is_file():
            return None
        return path


class S3ObjectStore:
    """S3-compatible object store (AWS S3, MinIO, Cloudflare R2) using clean relative object keys."""

    def __init__(
        self,
        *,
        bucket: str,
        region: str = "us-east-1",
        endpoint_url: str = "",
        access_key_id: str = "",
        secret_access_key: str = "",
        key_prefix: str = "uploads",
        force_path_style: bool = True,
        client: Any | None = None,
    ) -> None:
        cleaned_bucket = bucket.strip()
        if not cleaned_bucket:
            raise ValueError("S3_BUCKET must be configured when STORAGE_BACKEND=s3")
        self._bucket = cleaned_bucket
        self._region = region.strip() or "us-east-1"
        self._endpoint_url = endpoint_url.strip() or None
        self._access_key_id = access_key_id.strip() or None
        self._secret_access_key = secret_access_key.strip() or None
        self._prefix = key_prefix.strip().strip("/")
        self._force_path_style = force_path_style
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            boto3 = importlib.import_module("boto3")
            botocore_config = importlib.import_module("botocore.config")
        except ImportError as exc:
            raise RuntimeError(
                "STORAGE_BACKEND=s3 requires optional dependency 'boto3' "
                "(install with: uv sync --extra s3 or pip install 'boto3>=1.35.0')."
            ) from exc

        cfg = botocore_config.Config(
            s3={"addressing_style": "path" if self._force_path_style else "auto"},
            retries={"max_attempts": 3, "mode": "standard"},
        )
        kwargs: dict[str, Any] = {
            "service_name": "s3",
            "region_name": self._region,
            "config": cfg,
        }
        if self._endpoint_url:
            kwargs["endpoint_url"] = self._endpoint_url
        if self._access_key_id and self._secret_access_key:
            kwargs["aws_access_key_id"] = self._access_key_id
            kwargs["aws_secret_access_key"] = self._secret_access_key
        self._client = boto3.client(**kwargs)
        return self._client

    def _validated_key(self, storage_path: str) -> str:
        raw = (storage_path or "").strip()
        if not raw:
            raise ValueError("S3 object key must not be empty")
        if raw.startswith("/") or "\\" in raw or raw.startswith("s3://"):
            raise ValueError(f"Invalid S3 object key (must be relative): {storage_path!r}")
        posix = PurePosixPath(raw)
        if any(part in {"", ".", ".."} for part in posix.parts):
            raise ValueError(f"S3 object key contains unsafe path segment: {storage_path!r}")
        normalized = posix.as_posix()
        if self._prefix and not (normalized == self._prefix or normalized.startswith(f"{self._prefix}/")):
            raise ValueError(f"S3 object key escapes configured prefix {self._prefix!r}: {storage_path!r}")
        return normalized

    def put(self, *, source_name: str, content: bytes) -> str:
        extension = _safe_extension(source_name)
        filename = f"{uuid4()}{extension}"
        key = f"{self._prefix}/{filename}" if self._prefix else filename
        client = self._get_client()
        client.put_object(Bucket=self._bucket, Key=key, Body=content)
        return key

    def get(self, storage_path: str) -> bytes:
        key = self._validated_key(storage_path)
        client = self._get_client()
        try:
            response = client.get_object(Bucket=self._bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            err_code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
            if err_code in {"NoSuchKey", "404", "NotFound"}:
                raise FileNotFoundError(key) from exc
            raise
        body = response["Body"]
        return bytes(body.read())

    def delete(self, storage_path: str) -> None:
        if not storage_path:
            return
        key = self._validated_key(storage_path)
        client = self._get_client()
        client.delete_object(Bucket=self._bucket, Key=key)

    async def put_async(self, *, source_name: str, content: bytes) -> str:
        return await asyncio.to_thread(self.put, source_name=source_name, content=content)

    async def get_async(self, storage_path: str) -> bytes:
        return await asyncio.to_thread(self.get, storage_path)

    async def delete_async(self, storage_path: str) -> None:
        await asyncio.to_thread(self.delete, storage_path)

    def resolve_local_path(self, storage_path: str) -> Path | None:
        del storage_path
        return None


def build_object_store(settings: Settings | None = None) -> ObjectStore:
    resolved = settings or get_settings()
    backend = (resolved.storage_backend or "local").strip().lower()
    if backend == "local":
        return LocalObjectStore(resolved.ingestion_storage_dir)
    if backend == "s3":
        return S3ObjectStore(
            bucket=resolved.s3_bucket,
            region=resolved.s3_region,
            endpoint_url=resolved.s3_endpoint_url,
            access_key_id=resolved.s3_access_key_id,
            secret_access_key=resolved.s3_secret_access_key,
            key_prefix=resolved.s3_key_prefix,
            force_path_style=resolved.s3_force_path_style,
        )
    raise ValueError(
        f"Unsupported STORAGE_BACKEND={resolved.storage_backend!r}. "
        "Supported backends are 'local' and 's3'."
    )
