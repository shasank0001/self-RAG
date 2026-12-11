from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import UTC, datetime
import hmac
import json
import logging
import os
from typing import Any, AsyncIterator
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
import httpx

logger = logging.getLogger(__name__)

app = FastAPI(title="Engineering Research Companion A2A Agent", version="1.1.0")

_MAX_TASKS = 1000
_TASKS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_ACTIVE_TASKS: dict[str, asyncio.Task[Any]] = {}
_CANCELED_TASKS: OrderedDict[str, None] = OrderedDict()
_MAX_CANCELED_TASKS = 1024

_SYSTEM_PROMPT = (
    "You are the Engineering Research Companion A2A agent. "
    "Provide concise, accurate, actionable engineering guidance, architecture checklists, "
    "and troubleshooting steps. Be explicit when information depends on workspace-specific docs."
)


def _public_base_url() -> str:
    return os.getenv("COMPANION_PUBLIC_URL", "http://companion-agent:8010").rstrip("/")


def _configured_auth_token() -> str:
    return (os.getenv("COMPANION_AUTH_TOKEN") or "").strip()


def _resolve_llm_config() -> dict[str, str]:
    explicit_provider = (os.getenv("COMPANION_LLM_PROVIDER") or "").strip().lower()
    explicit_model = (os.getenv("COMPANION_LLM_MODEL") or "").strip()
    openrouter_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    ollama_url = (os.getenv("OLLAMA_BASE_URL") or "").strip()

    if explicit_provider == "openrouter" or (not explicit_provider and openrouter_key):
        if openrouter_key:
            return {
                "provider": "openrouter",
                "base_url": (os.getenv("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/"),
                "api_key": openrouter_key,
                "model": explicit_model or "openai/gpt-4o-mini",
            }
    if explicit_provider == "openai" or (not explicit_provider and openai_key):
        if openai_key:
            return {
                "provider": "openai",
                "base_url": (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/"),
                "api_key": openai_key,
                "model": explicit_model or "gpt-4o-mini",
            }
    if explicit_provider == "ollama" or (not explicit_provider and ollama_url):
        if ollama_url:
            return {
                "provider": "ollama",
                "base_url": ollama_url.rstrip("/"),
                "api_key": "",
                "model": explicit_model or "llama3.2",
            }
    return {"provider": "fallback", "base_url": "", "api_key": "", "model": "deterministic-fallback"}


def _agent_card() -> dict[str, Any]:
    endpoint = f"{_public_base_url()}/a2a"
    llm_cfg = _resolve_llm_config()
    card: dict[str, Any] = {
        "name": "Engineering Research Companion",
        "description": (
            "LLM-backed reference A2A peer specializing in architecture reviews, "
            "Postgres/pgvector guidance, and incident triage."
        ),
        "version": "1.1.0",
        "url": endpoint,
        "supportedInterfaces": [
            {"url": endpoint, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "capabilities": {"streaming": True, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": [
            {
                "id": "engineering_research",
                "name": "Engineering Research & Review",
                "description": (
                    f"Answers delegated engineering questions using {llm_cfg['provider']} "
                    f"({llm_cfg['model']}) with SSE streaming and task cancellation."
                ),
                "tags": ["research", "architecture", "a2a-companion"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain", "application/json"],
            }
        ],
    }
    if _configured_auth_token():
        card["securitySchemes"] = {
            "bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "Static Token"}
        }
        card["security"] = [{"bearerAuth": []}]
    return card


def _check_bearer_auth(request: Request) -> JSONResponse | None:
    expected = _configured_auth_token()
    if not expected:
        return None
    header = (request.headers.get("authorization") or "").strip()
    parts = header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return JSONResponse(
            status_code=401,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Missing Bearer token"}},
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not hmac.compare_digest(parts[1].strip(), expected):
        return JSONResponse(
            status_code=401,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Invalid Bearer token"}},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return None


def _store_task(task: dict[str, Any]) -> None:
    task_id = str(task["id"])
    _TASKS[task_id] = task
    _TASKS.move_to_end(task_id)
    while len(_TASKS) > _MAX_TASKS:
        _TASKS.popitem(last=False)


def _fallback_response(prompt: str) -> tuple[str, dict[str, Any]]:
    text = (
        f"[Offline fallback — no LLM provider configured] Companion summary for: \"{prompt[:200]}\"\n"
        "- Configure OPENROUTER_API_KEY, OPENAI_API_KEY, or OLLAMA_BASE_URL to enable live LLM synthesis.\n"
        "- Ground project-specific decisions against your authorized Self-RAG Atlas bins."
    )
    meta = {
        "agent": "Engineering Research Companion",
        "provider": "fallback",
        "model": "deterministic-fallback",
        "fallback": True,
    }
    return text, meta


async def _generate_llm_response(prompt: str) -> tuple[str, dict[str, Any]]:
    cfg = _resolve_llm_config()
    provider = cfg["provider"]
    if provider == "fallback":
        return _fallback_response(prompt)

    timeout = httpx.Timeout(60.0, connect=10.0)
    if provider in {"openrouter", "openai"}:
        headers = {
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": cfg["model"],
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{cfg['base_url']}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        choices = data.get("choices") or []
        content = str(((choices[0].get("message") or {}).get("content") or "") if choices else "").strip()
        return content, {
            "agent": "Engineering Research Companion",
            "provider": provider,
            "model": cfg["model"],
            "fallback": False,
        }

    # Ollama /api/chat
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(f"{cfg['base_url']}/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()
    content = str(((data.get("message") or {}).get("content") or "")).strip()
    return content, {
        "agent": "Engineering Research Companion",
        "provider": "ollama",
        "model": cfg["model"],
        "fallback": False,
    }


async def _stream_llm_tokens(prompt: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    cfg = _resolve_llm_config()
    provider = cfg["provider"]
    meta = {
        "agent": "Engineering Research Companion",
        "provider": provider,
        "model": cfg["model"],
        "fallback": provider == "fallback",
    }
    if provider == "fallback":
        text, fallback_meta = _fallback_response(prompt)
        yield text, fallback_meta
        return

    timeout = httpx.Timeout(60.0, connect=10.0)
    if provider in {"openrouter", "openai"}:
        headers = {
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": cfg["model"],
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "stream": True,
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", f"{cfg['base_url']}/chat/completions", headers=headers, json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    stripped = line.strip()
                    if not stripped.startswith("data:"):
                        continue
                    data_str = stripped[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    delta = ((choices[0].get("delta") or {}).get("content") or "") if choices else ""
                    if delta:
                        yield str(delta), meta
        return

    # Ollama streaming NDJSON
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "stream": True,
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", f"{cfg['base_url']}/api/chat", json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    chunk = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                token = str(((chunk.get("message") or {}).get("content") or ""))
                if token:
                    yield token, meta


def _extract_prompt(params: dict[str, Any]) -> str:
    msg = params.get("message") if isinstance(params.get("message"), dict) else {}
    parts = msg.get("parts") if isinstance(msg.get("parts"), list) else []
    return " ".join(
        str(p.get("text", "")).strip()
        for p in parts
        if isinstance(p, dict) and p.get("text")
    ).strip()


def _build_task_dict(
    *,
    task_id: str,
    context_id: str,
    state: str,
    answer: str = "",
    meta: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    artifacts: list[dict[str, Any]] = []
    if answer or meta:
        parts: list[dict[str, Any]] = []
        if answer:
            parts.append({"kind": "text", "text": answer})
        if meta:
            parts.append({"kind": "data", "data": meta})
        artifacts.append(
            {
                "artifactId": f"art-{task_id[:10]}",
                "name": "companion_research",
                "parts": parts,
            }
        )
    status_obj: dict[str, Any] = {"state": state, "timestamp": datetime.now(UTC).isoformat()}
    if error_message:
        status_obj["message"] = {"role": "agent", "parts": [{"kind": "text", "text": error_message}]}
    return {
        "id": task_id,
        "contextId": context_id,
        "status": status_obj,
        "artifacts": artifacts,
    }


def _cancel_task_by_id(task_id: str) -> dict[str, Any] | None:
    task = _TASKS.get(task_id)
    if task is None:
        return None
    if task["status"]["state"] not in {"completed", "failed", "canceled"}:
        while len(_CANCELED_TASKS) >= _MAX_CANCELED_TASKS:
            _CANCELED_TASKS.popitem(last=False)
        _CANCELED_TASKS[task_id] = None
        _CANCELED_TASKS.move_to_end(task_id)
        active = _ACTIVE_TASKS.get(task_id)
        if active is not None and not active.done():
            active.cancel()
        task["status"] = {"state": "canceled", "timestamp": datetime.now(UTC).isoformat()}
        _store_task(task)
    return task


@app.get("/health")
async def health() -> dict[str, Any]:
    cfg = _resolve_llm_config()
    return {
        "status": "ok",
        "agent": "companion-agent",
        "provider": cfg["provider"],
        "model": cfg["model"],
        "auth_enabled": bool(_configured_auth_token()),
    }


@app.get("/.well-known/agent.json")
@app.get("/.well-known/agent-card.json")
async def agent_card() -> JSONResponse:
    return JSONResponse(content=_agent_card())


@app.post("/a2a")
async def a2a_rpc(request: Request) -> Response:
    auth_error = _check_bearer_auth(request)
    if auth_error is not None:
        return auth_error

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: invalid JSON"}},
        )
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
        )
    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") if isinstance(body.get("params"), dict) else {}

    if method == "message/send":
        prompt = _extract_prompt(params)
        if not prompt:
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Missing message text"}}
            )

        task_id = uuid4().hex
        context_id = str(params.get("contextId") or uuid4().hex)
        _store_task(_build_task_dict(task_id=task_id, context_id=context_id, state="working"))

        exec_task = asyncio.create_task(_generate_llm_response(prompt))
        _ACTIVE_TASKS[task_id] = exec_task
        try:
            answer, meta = await exec_task
            if task_id in _CANCELED_TASKS:
                task = _build_task_dict(task_id=task_id, context_id=context_id, state="canceled")
            else:
                task = _build_task_dict(
                    task_id=task_id,
                    context_id=context_id,
                    state="completed",
                    answer=answer,
                    meta=meta,
                )
        except asyncio.CancelledError:
            task = _build_task_dict(task_id=task_id, context_id=context_id, state="canceled")
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Companion LLM upstream request failed: %s", exc)
            if task_id in _CANCELED_TASKS:
                task = _build_task_dict(task_id=task_id, context_id=context_id, state="canceled")
            else:
                task = _build_task_dict(
                    task_id=task_id,
                    context_id=context_id,
                    state="failed",
                    error_message=f"LLM upstream request failed: {exc}",
                )
        finally:
            _ACTIVE_TASKS.pop(task_id, None)
            _CANCELED_TASKS.pop(task_id, None)

        _store_task(task)
        return JSONResponse(content={"jsonrpc": "2.0", "id": req_id, "result": task})

    if method == "message/stream":
        prompt = _extract_prompt(params)
        if not prompt:
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Missing message text"}}
            )

        task_id = uuid4().hex
        context_id = str(params.get("contextId") or uuid4().hex)
        _store_task(_build_task_dict(task_id=task_id, context_id=context_id, state="working"))

        async def event_stream() -> AsyncIterator[str]:
            current_task = asyncio.current_task()
            if current_task is not None:
                _ACTIVE_TASKS[task_id] = current_task

            working_evt = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "kind": "status-update",
                    "taskId": task_id,
                    "contextId": context_id,
                    "status": {"state": "working"},
                    "final": False,
                },
            }
            yield f"data: {json.dumps(working_evt)}\n\n"

            chunks: list[str] = []
            last_meta: dict[str, Any] | None = None
            state = "completed"
            err_msg: str | None = None

            try:
                async for token, meta in _stream_llm_tokens(prompt):
                    if task_id in _CANCELED_TASKS:
                        raise asyncio.CancelledError()
                    chunks.append(token)
                    last_meta = meta
                    delta_evt = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "kind": "artifact-update",
                            "taskId": task_id,
                            "contextId": context_id,
                            "append": True,
                            "artifact": {
                                "artifactId": f"art-{task_id[:10]}",
                                "name": "companion_research",
                                "parts": [{"kind": "text", "text": token}],
                            },
                        },
                    }
                    yield f"data: {json.dumps(delta_evt)}\n\n"
                if task_id in _CANCELED_TASKS:
                    state = "canceled"
            except asyncio.CancelledError:
                state = "canceled"
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                logger.warning("Companion streaming LLM request failed: %s", exc)
                if task_id in _CANCELED_TASKS:
                    state = "canceled"
                else:
                    state = "failed"
                    err_msg = f"LLM upstream request failed: {exc}"
            finally:
                _ACTIVE_TASKS.pop(task_id, None)
                _CANCELED_TASKS.pop(task_id, None)

            final_task = _build_task_dict(
                task_id=task_id,
                context_id=context_id,
                state=state,
                answer="".join(chunks),
                meta=last_meta,
                error_message=err_msg,
            )
            _store_task(final_task)

            if state == "completed" and last_meta is not None:
                meta_evt = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "kind": "artifact-update",
                        "taskId": task_id,
                        "contextId": context_id,
                        "artifact": {
                            "artifactId": f"art-{task_id[:10]}",
                            "name": "companion_research",
                            "parts": [{"kind": "data", "data": last_meta}],
                        },
                    },
                }
                yield f"data: {json.dumps(meta_evt)}\n\n"

            final_evt = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "kind": "status-update",
                    "taskId": task_id,
                    "contextId": context_id,
                    "status": final_task["status"],
                    "final": True,
                },
            }
            yield f"data: {json.dumps(final_evt)}\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    if method == "tasks/get":
        task_id = str(params.get("id") or "")
        task = _TASKS.get(task_id)
        if not task:
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Task not found"}}
            )
        return JSONResponse(content={"jsonrpc": "2.0", "id": req_id, "result": task})

    if method == "tasks/cancel":
        task_id = str(params.get("id") or "")
        canceled = _cancel_task_by_id(task_id)
        if canceled is None:
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Task not found"}}
            )
        return JSONResponse(content={"jsonrpc": "2.0", "id": req_id, "result": canceled})

    return JSONResponse(
        content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    )
