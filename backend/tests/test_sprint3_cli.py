from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.cli import main as cli_main


def _patch_httpx_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    recorded: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request)

    transport = httpx.MockTransport(_wrapped)
    real_client = httpx.Client

    class _MockClient(real_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(cli_main.httpx, "Client", _MockClient)
    return recorded


def test_cli_init_and_login_save_secure_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "atlas" / "config.json"
    monkeypatch.setenv("ATLAS_CONFIG_PATH", str(cfg_path))

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/api/v1/auth/register":
            body = json.loads(req.content)
            assert body == {"email": "dev@example.com", "password": "secret-password"}
            return httpx.Response(201, json={"access_token": "tok_local_123"})
        raise AssertionError(f"Unexpected request {req.method} {req.url}")

    _patch_httpx_client(monkeypatch, handler)

    assert cli_main.main(["init", "--url", "http://atlas.local:8000/"]) == 0
    out = capsys.readouterr().out
    assert "http://atlas.local:8000 (health: ok (200))" in out
    assert cfg_path.exists()
    mode = os.stat(cfg_path).st_mode & 0o777
    assert mode == 0o600

    assert (
        cli_main.main(
            [
                "login",
                "--email",
                "dev@example.com",
                "--password",
                "secret-password",
                "--register",
                "--workspace",
                "ws-1",
            ]
        )
        == 0
    )
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["access_token"] == "tok_local_123"
    assert saved["workspace_id"] == "ws-1"
    assert saved["url"] == "http://atlas.local:8000"


def test_cli_bin_ingest_ask_and_key_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("ATLAS_CONFIG_PATH", str(cfg_path))
    cli_main.save_config({"url": "http://atlas.test", "access_token": "jwt-tok"})

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "guide.md").write_text("# Guide\nHello world", encoding="utf-8")
    (docs_dir / ".hidden.md").write_text("skip hidden", encoding="utf-8")
    (docs_dir / "ignore.bin").write_bytes(b"\x00\x01")

    job_polls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal job_polls
        assert req.headers.get("Authorization") == "Bearer jwt-tok"
        if req.method == "POST" and req.url.path == "/api/v1/bins":
            payload = json.loads(req.content)
            assert payload["title"] == "Docs"
            assert payload["contextual_retrieval_enabled"] is True
            return httpx.Response(201, json={"id": "bin-1", "title": "Docs"})
        if req.method == "GET" and req.url.path == "/api/v1/bins":
            return httpx.Response(200, json=[{"id": "bin-1", "title": "Docs", "description": "Team docs"}])
        if req.method == "DELETE" and req.url.path == "/api/v1/bins/bin-1":
            return httpx.Response(204)
        if req.method == "POST" and req.url.path == "/api/v1/bins/bin-1/items/upload":
            return httpx.Response(202, json={"item_id": "item-1", "job_id": "job-1", "status": "queued"})
        if req.method == "GET" and req.url.path == "/api/v1/ingestion/jobs/job-1":
            job_polls += 1
            return httpx.Response(200, json={"id": "job-1", "status": "succeeded"})
        if req.method == "POST" and req.url.path == "/mcp":
            rpc = json.loads(req.content)
            assert rpc["method"] == "tools/call"
            assert rpc["params"]["name"] == "ask_bins"
            assert rpc["params"]["arguments"]["verification_mode"] == "strict"
            assert rpc["params"]["arguments"]["bin_ids"] == ["bin-1"]
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "isError": False,
                        "structuredContent": {
                            "answer": "Policy says 20 days [1].",
                            "grounded": True,
                            "abstained": False,
                            "verification_mode": "strict",
                            "confidence": 0.94,
                            "citations": [{"item_name": "guide.md", "bin_title": "Docs"}],
                        },
                    },
                },
            )
        if req.method == "POST" and req.url.path == "/api/v1/api-keys":
            payload = json.loads(req.content)
            assert payload["scopes"] == ["read", "write"]
            assert payload["allowed_bin_ids"] == ["bin-1"]
            assert payload["max_requests_per_day"] == 250
            assert payload["max_cost_usd_per_day"] == 2.5
            return httpx.Response(
                201,
                json={
                    "id": "key-1",
                    "name": "CI Bot",
                    "scopes": ["read", "write"],
                    "api_key": "srk_secret_once",
                },
            )
        if req.method == "GET" and req.url.path == "/api/v1/api-keys":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "key-1",
                        "name": "CI Bot",
                        "key_prefix": "srk_secr",
                        "scopes": ["read", "write"],
                        "requests_today": 3,
                        "max_requests_per_day": 250,
                        "revoked_at": None,
                    }
                ],
            )
        if req.method == "DELETE" and req.url.path == "/api/v1/api-keys/key-1":
            return httpx.Response(204)
        raise AssertionError(f"Unexpected request {req.method} {req.url}")

    _patch_httpx_client(monkeypatch, handler)
    monkeypatch.setattr(cli_main.time, "sleep", lambda _s: None)

    assert cli_main.main(["bin", "create", "Docs", "--contextual"]) == 0
    assert "Created bin 'Docs' (bin-1)" in capsys.readouterr().out

    assert cli_main.main(["bin", "list"]) == 0
    assert "bin-1  Docs — Team docs" in capsys.readouterr().out

    assert cli_main.main(["ingest", str(docs_dir), "--bin", "bin-1", "--wait"]) == 0
    ingest_out = capsys.readouterr().out
    assert "guide.md" in ingest_out
    assert "status=succeeded" in ingest_out
    assert ".hidden.md" not in ingest_out
    assert job_polls == 1

    assert cli_main.main(["ask", "What is the policy?", "--bin", "bin-1", "--mode", "strict", "--json"]) == 0
    ask_json = json.loads(capsys.readouterr().out)
    assert ask_json["grounded"] is True
    assert ask_json["verification_mode"] == "strict"

    assert (
        cli_main.main(
            [
                "key",
                "create",
                "--name",
                "CI Bot",
                "--bins",
                "bin-1",
                "--scope",
                "read,write",
                "--max-requests-per-day",
                "250",
                "--max-cost-usd",
                "2.5",
            ]
        )
        == 0
    )
    key_out = capsys.readouterr().out
    assert "srk_secret_once" in key_out

    assert cli_main.main(["key", "list"]) == 0
    assert "reqs=3/250" in capsys.readouterr().out

    assert cli_main.main(["key", "revoke", "key-1"]) == 0
    assert "Revoked API key key-1" in capsys.readouterr().out

    assert cli_main.main(["bin", "delete", "bin-1"]) == 0
    assert "Deleted bin bin-1" in capsys.readouterr().out


def test_cli_mcp_config_outputs_all_clients(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ATLAS_CONFIG_PATH", str(tmp_path / "missing.json"))

    assert (
        cli_main.main(
            ["mcp", "config", "--client", "cursor", "--key", "srk_demo", "--url", "http://localhost:8000", "--workspace", "ws-9"]
        )
        == 0
    )
    cursor_cfg = json.loads(capsys.readouterr().out)
    assert cursor_cfg["mcpServers"]["self-rag-atlas"]["url"] == "http://localhost:8000/mcp"
    assert cursor_cfg["mcpServers"]["self-rag-atlas"]["headers"]["Authorization"] == "Bearer srk_demo"
    assert cursor_cfg["mcpServers"]["self-rag-atlas"]["headers"]["X-Workspace-ID"] == "ws-9"

    assert cli_main.main(["mcp", "config", "--client", "claude-desktop", "--key", "srk_demo"]) == 0
    desktop_cfg = json.loads(capsys.readouterr().out)
    assert desktop_cfg["mcpServers"]["self-rag-atlas"]["url"] == "http://localhost:8000/mcp"

    assert cli_main.main(["mcp", "config", "--client", "claude-code", "--key", "srk_demo", "--workspace", "ws-9"]) == 0
    claude_cmd = capsys.readouterr().out.strip()
    assert claude_cmd.startswith("claude mcp add --transport http self-rag-atlas http://localhost:8000/mcp")
    assert "Authorization: Bearer srk_demo" in claude_cmd
    assert "X-Workspace-ID: ws-9" in claude_cmd


def test_cli_parent_url_flag_not_clobbered_by_subparser_and_ingest_continues_on_partial_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "cfg.json"
    monkeypatch.setenv("ATLAS_CONFIG_PATH", str(cfg_path))

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        if req.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "tok-parent"})
        if req.url.path == "/api/v1/bins/bin-1/items/upload":
            if b"bad" in req.content:
                return httpx.Response(400, json={"detail": "corrupt file"})
            return httpx.Response(202, json={"item_id": "ok-item", "job_id": "ok-job", "status": "queued"})
        raise AssertionError(f"Unexpected {req.method} {req.url}")

    _patch_httpx_client(monkeypatch, handler)

    # Parent --url before subcommand `login` must NOT be clobbered to None.
    assert cli_main.main(["--url", "http://custom.atlas:9000", "login", "--email", "a@b.com", "--password", "pw"]) == 0
    assert seen_urls[0] == "http://custom.atlas:9000/api/v1/auth/login"

    # Directory ingest continues after one failing file and returns exit code 1 with partial success recorded.
    d = tmp_path / "batch"
    d.mkdir()
    (d / "01_bad.md").write_text("bad", encoding="utf-8")
    (d / "02_good.md").write_text("good", encoding="utf-8")
    capsys.readouterr()
    rc = cli_main.main(["ingest", str(d), "--bin", "bin-1", "--json"])
    assert rc == 1
    out_rows = json.loads(capsys.readouterr().out)
    assert len(out_rows) == 2
    assert out_rows[0]["status"] == "failed"
    assert out_rows[1]["status"] == "queued"
