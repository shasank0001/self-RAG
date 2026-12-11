from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient


def _load_companion_module() -> Any:
    root = Path(__file__).resolve().parents[2]
    app_path = root / "companion-agent" / "app.py"
    spec = importlib.util.spec_from_file_location("companion_agent_app", app_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_companion_agent_fallback_and_auth_enforcement(monkeypatch) -> None:
    mod = _load_companion_module()
    for var in (
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "OLLAMA_BASE_URL",
        "COMPANION_LLM_PROVIDER",
        "COMPANION_LLM_MODEL",
        "COMPANION_AUTH_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    with TestClient(mod.app) as client:
        card = client.get("/.well-known/agent.json").json()
        assert card["capabilities"]["streaming"] is True
        assert "securitySchemes" not in card

        resp = client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "message/send",
                "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "Check pgvector"}]}},
            },
        )
        assert resp.status_code == 200
        result = resp.json()["result"]
        assert result["status"]["state"] == "completed"
        assert result["artifacts"][0]["parts"][1]["data"]["fallback"] is True

        # Enable bearer auth -> missing or wrong token returns 401; valid token succeeds.
        monkeypatch.setenv("COMPANION_AUTH_TOKEN", "secret-companion-token")
        auth_card = client.get("/.well-known/agent.json").json()
        assert "securitySchemes" in auth_card

        unauth = client.post(
            "/a2a",
            json={"jsonrpc": "2.0", "id": 2, "method": "tasks/get", "params": {"id": result["id"]}},
        )
        assert unauth.status_code == 401

        wrong = client.post(
            "/a2a",
            headers={"Authorization": "Bearer wrong-token"},
            json={"jsonrpc": "2.0", "id": 3, "method": "tasks/get", "params": {"id": result["id"]}},
        )
        assert wrong.status_code == 401

        valid = client.post(
            "/a2a",
            headers={"Authorization": "Bearer secret-companion-token"},
            json={"jsonrpc": "2.0", "id": 4, "method": "tasks/get", "params": {"id": result["id"]}},
        )
        assert valid.status_code == 200
        assert valid.json()["result"]["id"] == result["id"]


def test_companion_agent_real_llm_send_and_stream_via_httpx(monkeypatch) -> None:
    mod = _load_companion_module()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-123")
    monkeypatch.setenv("COMPANION_LLM_MODEL", "gpt-4o-mini")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("COMPANION_AUTH_TOKEN", raising=False)

    class FakeStreamResponse:
        def raise_for_status(self) -> None:
            return None

        async def aiter_lines(self):
            yield 'data: {"choices": [{"delta": {"content": "Hello "}}]}'
            yield 'data: {"choices": [{"delta": {"content": "from LLM!"}}]}'
            yield "data: [DONE]"

    class FakeStreamContext:
        async def __aenter__(self):
            return FakeStreamResponse()

        async def __aexit__(self, *args):
            return False

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, headers=None, json=None):
            assert url.endswith("/chat/completions")
            assert headers["Authorization"] == "Bearer sk-test-123"
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Real OpenAI answer"}}]},
                request=httpx.Request("POST", url),
            )

        def stream(self, method: str, url: str, headers=None, json=None):
            assert method == "POST"
            assert url.endswith("/chat/completions")
            return FakeStreamContext()

    monkeypatch.setattr(mod.httpx, "AsyncClient", FakeAsyncClient)

    with TestClient(mod.app) as client:
        send = client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "s1",
                "method": "message/send",
                "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "Summarize"}]}},
            },
        )
        assert send.status_code == 200
        res = send.json()["result"]
        assert res["artifacts"][0]["parts"][0]["text"] == "Real OpenAI answer"
        assert res["artifacts"][0]["parts"][1]["data"]["provider"] == "openai"
        assert res["artifacts"][0]["parts"][1]["data"]["fallback"] is False

        stream_resp = client.post(
            "/a2a",
            json={
                "jsonrpc": "2.0",
                "id": "s2",
                "method": "message/stream",
                "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "Stream it"}]}},
            },
        )
        assert stream_resp.status_code == 200
        assert "text/event-stream" in stream_resp.headers["content-type"]
        events = [
            json.loads(line.removeprefix("data: "))
            for line in stream_resp.text.splitlines()
            if line.startswith("data: ")
        ]
        token_parts = [
            e["result"]["artifact"]["parts"][0]["text"]
            for e in events
            if e["result"]["kind"] == "artifact-update" and e["result"].get("append") is True
        ]
        assert "".join(token_parts) == "Hello from LLM!"
        assert events[-1]["result"]["status"]["state"] == "completed"


@pytest.mark.asyncio
async def test_companion_agent_real_tasks_cancel(monkeypatch) -> None:
    mod = _load_companion_module()
    started = asyncio.Event()
    was_cancelled = False

    async def slow_llm(_prompt: str):
        nonlocal was_cancelled
        started.set()
        try:
            await asyncio.sleep(30)
            return "never", {}
        except asyncio.CancelledError:
            was_cancelled = True
            raise

    monkeypatch.setattr(mod, "_generate_llm_response", slow_llm)

    task_id = "cancel-test-task"
    mod._store_task(mod._build_task_dict(task_id=task_id, context_id="ctx-1", state="working"))
    exec_task = asyncio.create_task(mod._generate_llm_response("wait"))
    mod._ACTIVE_TASKS[task_id] = exec_task
    await asyncio.wait_for(started.wait(), timeout=2.0)

    canceled = mod._cancel_task_by_id(task_id)
    assert canceled is not None
    assert canceled["status"]["state"] == "canceled"

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(exec_task, timeout=2.0)
    assert was_cancelled is True
    mod._ACTIVE_TASKS.pop(task_id, None)
    mod._CANCELED_TASKS.pop(task_id, None)
