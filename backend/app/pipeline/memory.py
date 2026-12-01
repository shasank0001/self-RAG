from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from langgraph.checkpoint.memory import MemorySaver
from langgraph.store.memory import InMemoryStore

MemoryKind = Literal["semantic", "episodic"]


def memory_namespace(
    *,
    workspace_id: UUID | None,
    user_id: UUID,
    kind: MemoryKind,
) -> tuple[str, str, str]:
    """Build an isolated LangGraph Store namespace scoped by workspace, user, and memory kind."""
    scope = str(workspace_id) if workspace_id is not None else "personal"
    return (scope, str(user_id), kind)


def _to_psycopg_conninfo(database_url: str) -> str:
    if database_url.startswith("postgresql+asyncpg://"):
        return database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    if database_url.startswith("postgresql+psycopg://"):
        return database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    return database_url


@dataclass(slots=True)
class MemoryLayer:
    """Unified checkpointer (short-term thread state) + store (long-term cross-thread memory)."""

    checkpointer: Any
    store: Any

    async def put_memory(
        self,
        *,
        workspace_id: UUID | None,
        user_id: UUID,
        kind: MemoryKind,
        key: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self.store is None:
            return
        ns = memory_namespace(workspace_id=workspace_id, user_id=user_id, kind=kind)
        value = {"content": content, "kind": kind, **(metadata or {})}
        if hasattr(self.store, "aput"):
            await self.store.aput(ns, key, value)
        else:
            self.store.put(ns, key, value)

    async def recall_memories(
        self,
        *,
        workspace_id: UUID | None,
        user_id: UUID,
        query: str,
        kinds: tuple[MemoryKind, ...] = ("semantic", "episodic"),
        limit: int = 5,
    ) -> list[str]:
        if self.store is None or limit <= 0:
            return []
        collected: list[str] = []
        for kind in kinds:
            ns = memory_namespace(workspace_id=workspace_id, user_id=user_id, kind=kind)
            if hasattr(self.store, "asearch"):
                items = await self.store.asearch(ns, query=query, limit=limit)
            else:
                items = self.store.search(ns, query=query, limit=limit)
            for item in items:
                val = getattr(item, "value", None)
                if isinstance(val, dict) and isinstance(val.get("content"), str) and val["content"].strip():
                    collected.append(val["content"].strip())
        return collected[:limit]


def build_in_memory_layer() -> MemoryLayer:
    return MemoryLayer(checkpointer=MemorySaver(), store=InMemoryStore())


@asynccontextmanager
async def open_postgres_memory_layer(database_url: str) -> AsyncIterator[MemoryLayer]:
    """Open durable AsyncPostgresSaver + AsyncPostgresStore when configured, with clean teardown."""
    conninfo = _to_psycopg_conninfo(database_url)
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore

    async with (
        AsyncPostgresSaver.from_conn_string(conninfo) as checkpointer,
        AsyncPostgresStore.from_conn_string(conninfo) as store,
    ):
        await checkpointer.setup()
        await store.setup()
        yield MemoryLayer(checkpointer=checkpointer, store=store)
