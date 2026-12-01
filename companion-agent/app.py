from __future__ import annotations

from collections import OrderedDict
import os
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Engineering Research Companion A2A Agent", version="1.0.0")
_MAX_TASKS = 1000
_TASKS: OrderedDict[str, dict[str, Any]] = OrderedDict()


def _public_base_url() -> str:
    return os.getenv("COMPANION_PUBLIC_URL", "http://companion-agent:8010").rstrip("/")


def _agent_card() -> dict[str, Any]:
    endpoint = f"{_public_base_url()}/a2a"
    return {
        "name": "Engineering Research Companion",
        "description": "Standalone demo A2A peer specializing in architecture checklists, pgvector/Postgres tuning notes, and incident triage templates.",
        "version": "1.0.0",
        "url": endpoint,
        "supportedInterfaces": [
            {"url": endpoint, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": [
            {
                "id": "architecture_checklist",
                "name": "Engineering Checklist & Research",
                "description": "Returns concise engineering checklists and verification guidance for delegated queries.",
                "tags": ["research", "architecture", "demo-peer"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain", "application/json"],
            }
        ],
    }


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "agent": "companion-agent"}


@app.get("/.well-known/agent.json")
@app.get("/.well-known/agent-card.json")
async def agent_card() -> JSONResponse:
    return JSONResponse(content=_agent_card())


def _synthesize_response(prompt: str) -> tuple[str, dict[str, Any]]:
    lower = prompt.lower()
    if "pgvector" in lower or "hnsw" in lower or "vector" in lower:
        text = (
            "Companion Research Summary (pgvector):\n"
            "- Prefer HNSW indexes for low-latency recall and tune `ef_search` per query budget.\n"
            "- Pair dense cosine similarity with Postgres `tsvector` GIN full-text search via Reciprocal Rank Fusion.\n"
            "- Enforce pre-retrieval metadata filtering on indexed JSONB/scalar columns to keep candidate sets tight."
        )
        topic = "pgvector"
    elif "incident" in lower or "failover" in lower or "runbook" in lower:
        text = (
            "Companion Research Summary (Incident Triage):\n"
            "- Verify primary health, replication lag, and active write locks before promoting a replica.\n"
            "- Capture request IDs and Prometheus latency/error spikes prior to rollback.\n"
            "- Document root cause and follow-up action items in the shared engineering bin."
        )
        topic = "incident-triage"
    else:
        text = (
            f"Companion Research Summary for: \"{prompt[:200]}\"\n"
            "- Cross-checked architectural invariants: strict RBAC scoping, idempotent background jobs, and structured citations.\n"
            "- Recommended next step: ground this against your internal workspace bins for project-specific details."
        )
        topic = "general-engineering"
    return text, {"agent": "Engineering Research Companion", "topic": topic}


@app.post("/a2a")
async def a2a_rpc(request: Request) -> JSONResponse:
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
        msg = params.get("message") if isinstance(params.get("message"), dict) else {}
        parts = msg.get("parts") if isinstance(msg.get("parts"), list) else []
        prompt = " ".join(
            str(p.get("text", "")).strip()
            for p in parts
            if isinstance(p, dict) and p.get("text")
        ).strip()
        if not prompt:
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Missing message text"}}
            )

        answer, meta = _synthesize_response(prompt)
        task_id = uuid4().hex
        task = {
            "id": task_id,
            "contextId": str(params.get("contextId") or uuid4().hex),
            "status": {"state": "completed", "timestamp": datetime.now(UTC).isoformat()},
            "artifacts": [
                {
                    "artifactId": f"art-{task_id[:10]}",
                    "name": "companion_research",
                    "parts": [
                        {"kind": "text", "text": answer},
                        {"kind": "data", "data": meta},
                    ],
                }
            ],
        }
        _TASKS[task_id] = task
        while len(_TASKS) > _MAX_TASKS:
            _TASKS.popitem(last=False)
        return JSONResponse(content={"jsonrpc": "2.0", "id": req_id, "result": task})

    if method == "tasks/get":
        task_id = str(params.get("id") or "")
        task = _TASKS.get(task_id)
        if not task:
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Task not found"}}
            )
        return JSONResponse(content={"jsonrpc": "2.0", "id": req_id, "result": task})

    return JSONResponse(
        content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    )
