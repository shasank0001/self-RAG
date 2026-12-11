from __future__ import annotations

import argparse
from getpass import getpass
import json
import os
from pathlib import Path
import shlex
import sys
import time
from typing import Any

import httpx

DEFAULT_API_URL = "http://localhost:8000"
SUPPORTED_INGEST_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pdf",
        ".docx",
        ".pptx",
        ".xlsx",
        ".csv",
        ".html",
        ".htm",
        ".json",
        ".md",
        ".markdown",
        ".txt",
    }
)


def get_config_path() -> Path:
    override = os.getenv("ATLAS_CONFIG_PATH")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "self-rag-atlas" / "config.json"


def load_config() -> dict[str, Any]:
    path = get_config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(data: dict[str, Any]) -> Path:
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError as exc:
        print(f"Warning: could not set directory permissions on {path.parent}: {exc}", file=sys.stderr)
    tmp_path = path.with_suffix(".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp_path, path)
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        print(f"Warning: could not enforce 0600 permissions on {path}: {exc}", file=sys.stderr)
    return path


def _resolve_base_url(args: argparse.Namespace, cfg: dict[str, Any]) -> str:
    raw = (
        getattr(args, "url", None)
        or os.getenv("ATLAS_URL")
        or cfg.get("url")
        or DEFAULT_API_URL
    )
    return str(raw).strip().rstrip("/")


def _resolve_token(args: argparse.Namespace, cfg: dict[str, Any]) -> str:
    raw = (
        getattr(args, "token", None)
        or os.getenv("ATLAS_TOKEN")
        or cfg.get("access_token")
        or ""
    )
    return str(raw).strip()


def _resolve_workspace(args: argparse.Namespace, cfg: dict[str, Any]) -> str | None:
    raw = (
        getattr(args, "workspace", None)
        or os.getenv("ATLAS_WORKSPACE_ID")
        or cfg.get("workspace_id")
    )
    cleaned = str(raw).strip() if raw else ""
    return cleaned or None


def _auth_headers(args: argparse.Namespace, cfg: dict[str, Any], *, require_token: bool = True) -> dict[str, str]:
    token = _resolve_token(args, cfg)
    if require_token and not token:
        raise RuntimeError("Not authenticated. Run `atlas login --email ...` or set ATLAS_TOKEN.")
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    workspace_id = _resolve_workspace(args, cfg)
    if workspace_id:
        headers["X-Workspace-ID"] = workspace_id
    return headers


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            if isinstance(payload.get("error"), dict):
                return str(payload["error"].get("message") or payload["error"])
            if "detail" in payload:
                return str(payload["detail"])
    except ValueError:
        pass
    return response.text.strip() or f"HTTP {response.status_code}"


def _check_response(response: httpx.Response) -> Any:
    if response.status_code >= 400:
        raise RuntimeError(f"Request failed ({response.status_code}): {_extract_error_message(response)}")
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


def _cmd_init(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = str(getattr(args, "url", None) or cfg.get("url") or DEFAULT_API_URL).strip().rstrip("/")
    cfg["url"] = url
    workspace_arg = getattr(args, "workspace", None)
    if workspace_arg is not None:
        if workspace_arg.strip():
            cfg["workspace_id"] = workspace_arg.strip()
        else:
            cfg.pop("workspace_id", None)
    path = save_config(cfg)

    status_note = "skipped"
    if not args.skip_check:
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(f"{url}/api/v1/health")
                status_note = f"ok ({resp.status_code})" if resp.status_code < 400 else f"http {resp.status_code}"
        except httpx.HTTPError as exc:
            status_note = f"unreachable ({exc})"

    print(f"Saved Atlas config to {path}")
    print(f"API URL: {url} (health: {status_note})")
    if cfg.get("workspace_id"):
        print(f"Workspace: {cfg['workspace_id']}")
    return 0


def _cmd_login(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    email = str(args.email or "").strip()
    if not email:
        raise RuntimeError("--email is required")
    password = args.password if args.password is not None else getpass("Password: ")
    if not password:
        raise RuntimeError("Password must not be empty")

    endpoint = "/api/v1/auth/register" if args.register else "/api/v1/auth/login"
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            f"{url}{endpoint}",
            json={"email": email, "password": password},
        )
    data = _check_response(resp)
    token = str(data.get("access_token") or "")
    if not token:
        raise RuntimeError("Authentication response did not include an access_token")

    cfg["url"] = url
    cfg["access_token"] = token
    cfg["email"] = email
    workspace_arg = getattr(args, "workspace", None)
    if workspace_arg is not None:
        if workspace_arg.strip():
            cfg["workspace_id"] = workspace_arg.strip()
        else:
            cfg.pop("workspace_id", None)
    path = save_config(cfg)
    action = "Registered and logged in" if args.register else "Logged in"
    print(f"{action} as {email} (saved credentials to {path})")
    return 0


def _cmd_bin_list(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    headers = _auth_headers(args, cfg)
    with httpx.Client(timeout=20.0) as client:
        bins = _check_response(client.get(f"{url}/api/v1/bins", headers=headers))
    if args.json:
        print(json.dumps(bins, indent=2))
        return 0
    if not bins:
        print("No bins found.")
        return 0
    for b in bins:
        desc = f" — {b['description']}" if b.get("description") else ""
        print(f"{b['id']}  {b['title']}{desc}")
    return 0


def _cmd_bin_create(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    headers = _auth_headers(args, cfg)
    payload: dict[str, Any] = {
        "title": args.title,
        "contextual_retrieval_enabled": bool(args.contextual),
    }
    if args.description:
        payload["description"] = args.description
    with httpx.Client(timeout=20.0) as client:
        created = _check_response(client.post(f"{url}/api/v1/bins", headers=headers, json=payload))
    if args.json:
        print(json.dumps(created, indent=2))
    else:
        print(f"Created bin '{created['title']}' ({created['id']})")
    return 0


def _cmd_bin_delete(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    headers = _auth_headers(args, cfg)
    with httpx.Client(timeout=20.0) as client:
        _check_response(client.delete(f"{url}/api/v1/bins/{args.bin_id}", headers=headers))
    print(f"Deleted bin {args.bin_id}")
    return 0


def _collect_ingest_files(target: Path) -> list[Path]:
    if not target.exists():
        raise RuntimeError(f"Path not found: {target}")
    if target.is_file():
        return [target]
    files: list[Path] = []
    for candidate in sorted(target.rglob("*")):
        if not candidate.is_file():
            continue
        if any(part.startswith(".") for part in candidate.relative_to(target).parts):
            continue
        if candidate.suffix.lower() in SUPPORTED_INGEST_EXTENSIONS:
            files.append(candidate)
    if not files:
        raise RuntimeError(f"No supported documents found under {target}")
    return files


def _wait_for_job(client: httpx.Client, url: str, headers: dict[str, str], job_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        status_data = _check_response(client.get(f"{url}/api/v1/ingestion/jobs/{job_id}", headers=headers))
        state = str(status_data.get("status") or "").lower()
        if state in {"succeeded", "failed"}:
            return dict(status_data)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for ingestion job {job_id} (last status: {state})")
        time.sleep(1.0)


def _cmd_ingest(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    headers = _auth_headers(args, cfg)
    files = _collect_ingest_files(Path(args.path).expanduser())

    results: list[dict[str, Any]] = []
    any_failed = False

    with httpx.Client(timeout=60.0) as client:
        for file_path in files:
            try:
                content = file_path.read_bytes()
                resp = client.post(
                    f"{url}/api/v1/bins/{args.bin_id}/items/upload",
                    headers=headers,
                    files={"file": (file_path.name, content)},
                )
                accepted = _check_response(resp)
                entry: dict[str, Any] = {
                    "file": str(file_path),
                    "item_id": accepted["item_id"],
                    "job_id": accepted["job_id"],
                    "status": accepted["status"],
                }
                if args.wait:
                    final_job = _wait_for_job(client, url, headers, str(accepted["job_id"]), float(args.timeout))
                    entry["status"] = final_job["status"]
                    if final_job.get("last_error"):
                        entry["last_error"] = final_job["last_error"]
                    if str(final_job["status"]).lower() == "failed":
                        any_failed = True
                results.append(entry)
            except (OSError, RuntimeError, httpx.HTTPError) as exc:
                any_failed = True
                results.append(
                    {
                        "file": str(file_path),
                        "item_id": None,
                        "job_id": None,
                        "status": "failed",
                        "last_error": str(exc),
                    }
                )

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for entry in results:
            err = f" ({entry['last_error']})" if entry.get("last_error") else ""
            print(f"{entry['file']} -> item={entry['item_id']} job={entry['job_id']} status={entry['status']}{err}")
    return 1 if any_failed else 0


def _cmd_ask(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    headers = _auth_headers(args, cfg)
    bin_ids = _flatten_csv_arg(args.bin_ids)
    tool_args: dict[str, Any] = {
        "question": args.query,
        "verification_mode": args.mode,
    }
    if bin_ids:
        tool_args["bin_ids"] = bin_ids

    with httpx.Client(timeout=120.0) as client:
        rpc_resp = _check_response(
            client.post(
                f"{url}/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "ask_bins", "arguments": tool_args},
                },
            )
        )

    if "error" in rpc_resp:
        raise RuntimeError(f"MCP error: {rpc_resp['error'].get('message')}")
    result_obj = rpc_resp.get("result") or {}
    if result_obj.get("isError"):
        content = result_obj.get("content") or []
        msg = content[0].get("text") if content else "ask_bins failed"
        raise RuntimeError(str(msg))

    structured = result_obj.get("structuredContent") or {}
    if args.json:
        print(json.dumps(structured, indent=2))
        return 0

    print(structured.get("answer", ""))
    mode = structured.get("verification_mode", args.mode)
    grounded = structured.get("grounded", False)
    abstained = structured.get("abstained", False)
    confidence = float(structured.get("confidence", 0.0))
    status_label = "ABSTAINED" if abstained else ("VERIFIED" if grounded else "UNVERIFIED")
    print(f"\n[{status_label} | mode={mode} | confidence={confidence:.2f}]")
    citations = structured.get("citations") or []
    if citations:
        print("\nCitations:")
        for idx, cit in enumerate(citations, start=1):
            name = cit.get("item_name") or cit.get("source_name") or "document"
            bin_title = cit.get("bin_title") or ""
            suffix = f" ({bin_title})" if bin_title else ""
            print(f"  [{idx}] {name}{suffix}")
    return 0


def _flatten_csv_arg(values: list[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    for raw in values:
        for item in raw.split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _cmd_key_list(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    headers = _auth_headers(args, cfg)
    with httpx.Client(timeout=20.0) as client:
        keys = _check_response(client.get(f"{url}/api/v1/api-keys", headers=headers))
    if args.json:
        print(json.dumps(keys, indent=2))
        return 0
    if not keys:
        print("No API keys found.")
        return 0
    for k in keys:
        scopes = ",".join(k.get("scopes") or ["read"])
        state = "revoked" if k.get("revoked_at") else "active"
        reqs = k.get("requests_today", 0)
        cap = f"/{k['max_requests_per_day']}" if k.get("max_requests_per_day") is not None else ""
        print(f"{k['id']}  {k['name']}  {k['key_prefix']}…  scopes=[{scopes}]  reqs={reqs}{cap}  [{state}]")
    return 0


def _cmd_key_create(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    headers = _auth_headers(args, cfg)
    scopes = _flatten_csv_arg(args.scopes) or ["read"]
    bin_ids = _flatten_csv_arg(args.bins)
    payload: dict[str, Any] = {
        "name": args.name,
        "scopes": scopes,
    }
    if bin_ids:
        payload["allowed_bin_ids"] = bin_ids
    if args.expires_days is not None:
        payload["expires_in_days"] = args.expires_days
    if args.max_requests_per_day is not None:
        payload["max_requests_per_day"] = args.max_requests_per_day
    if args.max_cost_usd is not None:
        payload["max_cost_usd_per_day"] = args.max_cost_usd

    with httpx.Client(timeout=20.0) as client:
        created = _check_response(client.post(f"{url}/api/v1/api-keys", headers=headers, json=payload))
    if args.json:
        print(json.dumps(created, indent=2))
    else:
        print(f"Created API key '{created['name']}' ({created['id']})")
        print(f"Scopes: {', '.join(created['scopes'])}")
        print(f"Secret (shown once): {created['api_key']}")
    return 0


def _cmd_key_revoke(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    headers = _auth_headers(args, cfg)
    with httpx.Client(timeout=20.0) as client:
        _check_response(client.delete(f"{url}/api/v1/api-keys/{args.key_id}", headers=headers))
    print(f"Revoked API key {args.key_id}")
    return 0


def _cmd_mcp_config(args: argparse.Namespace) -> int:
    cfg = load_config()
    url = _resolve_base_url(args, cfg)
    mcp_url = f"{url}/mcp"
    api_key = (args.key or "YOUR_SRK_API_KEY").strip()
    workspace_id = _resolve_workspace(args, cfg)

    if args.client == "claude-code":
        parts = [
            "claude",
            "mcp",
            "add",
            "--transport",
            "http",
            "self-rag-atlas",
            mcp_url,
            "--header",
            f"Authorization: Bearer {api_key}",
        ]
        if workspace_id:
            parts.extend(["--header", f"X-Workspace-ID: {workspace_id}"])
        print(" ".join(shlex.quote(p) for p in parts))
        return 0

    headers: dict[str, str] = {"Authorization": f"Bearer {api_key}"}
    if workspace_id:
        headers["X-Workspace-ID"] = workspace_id
    snippet = {
        "mcpServers": {
            "self-rag-atlas": {
                "url": mcp_url,
                "headers": headers,
            }
        }
    }
    print(json.dumps(snippet, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atlas",
        description="Self-RAG Atlas developer CLI for headless ingestion, verified Q&A, scoped keys, and MCP setup.",
    )
    parser.add_argument("--url", default=None, help="Atlas API base URL override (default: from config or http://localhost:8000)")
    parser.add_argument("--token", default=None, help="User JWT bearer token (or srk_* API key for `atlas ask` / MCP)")
    parser.add_argument("--workspace", default=None, help="Optional workspace UUID header override (or ATLAS_WORKSPACE_ID env)")

    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize local Atlas CLI configuration")
    p_init.add_argument("--url", default=argparse.SUPPRESS, help="Atlas API base URL (default: http://localhost:8000)")
    p_init.add_argument("--workspace", default=argparse.SUPPRESS, help="Optional default workspace UUID")
    p_init.add_argument("--skip-check", action="store_true", help="Skip API health check during init")
    p_init.set_defaults(func=_cmd_init)

    # login
    p_login = sub.add_parser("login", help="Sign in (or register) with local auth and save bearer token")
    p_login.add_argument("--email", required=True, help="Account email address")
    p_login.add_argument("--password", default=None, help="Account password (prompts securely if omitted)")
    p_login.add_argument("--register", action="store_true", help="Register a new local account before saving token")
    p_login.add_argument("--url", default=argparse.SUPPRESS, help="Atlas API base URL override")
    p_login.add_argument("--workspace", default=argparse.SUPPRESS, help="Optional default workspace UUID")
    p_login.set_defaults(func=_cmd_login)

    # bin
    p_bin = sub.add_parser("bin", help="Manage knowledge bins")
    bin_sub = p_bin.add_subparsers(dest="bin_command", required=True)

    p_bin_list = bin_sub.add_parser("list", help="List accessible bins")
    p_bin_list.add_argument("--json", action="store_true", help="Output raw JSON")
    p_bin_list.set_defaults(func=_cmd_bin_list)

    p_bin_create = bin_sub.add_parser("create", help="Create a new knowledge bin")
    p_bin_create.add_argument("title", help="Bin title")
    p_bin_create.add_argument("--description", default=None, help="Optional bin description")
    p_bin_create.add_argument("--contextual", action="store_true", help="Enable opt-in LLM contextual retrieval prefixing")
    p_bin_create.add_argument("--json", action="store_true", help="Output raw JSON")
    p_bin_create.set_defaults(func=_cmd_bin_create)

    p_bin_delete = bin_sub.add_parser("delete", help="Delete a bin by UUID")
    p_bin_delete.add_argument("bin_id", help="Bin UUID")
    p_bin_delete.set_defaults(func=_cmd_bin_delete)

    # ingest
    p_ingest = sub.add_parser("ingest", help="Upload a file or directory of documents into a bin")
    p_ingest.add_argument("path", help="File or directory path to ingest")
    p_ingest.add_argument("--bin", dest="bin_id", required=True, help="Target bin UUID")
    p_ingest.add_argument("--wait", action="store_true", help="Poll ingestion jobs until succeeded or failed")
    p_ingest.add_argument("--timeout", type=float, default=120.0, help="Seconds to wait per job when --wait is set")
    p_ingest.add_argument("--json", action="store_true", help="Output raw JSON")
    p_ingest.set_defaults(func=_cmd_ingest)

    # ask
    p_ask = sub.add_parser("ask", help="Run grounded Self-RAG Q&A against one or more bins")
    p_ask.add_argument("query", help="Question to ask")
    p_ask.add_argument("--bin", dest="bin_ids", action="append", default=None, help="Bin UUID (repeatable or comma-separated)")
    p_ask.add_argument(
        "--mode",
        choices=["fast", "balanced", "strict"],
        default="balanced",
        help="Verification rigor (fast, balanced, or strict)",
    )
    p_ask.add_argument("--json", action="store_true", help="Output raw grounding JSON contract")
    p_ask.set_defaults(func=_cmd_ask)

    # key
    p_key = sub.add_parser("key", help="Manage scoped agent API keys")
    key_sub = p_key.add_subparsers(dest="key_command", required=True)

    p_key_list = key_sub.add_parser("list", help="List API keys")
    p_key_list.add_argument("--json", action="store_true", help="Output raw JSON")
    p_key_list.set_defaults(func=_cmd_key_list)

    p_key_create = key_sub.add_parser("create", help="Create a scoped API key")
    p_key_create.add_argument("--name", required=True, help="Human-readable key name")
    p_key_create.add_argument("--bins", action="append", default=None, help="Comma-separated or repeatable bin UUIDs")
    p_key_create.add_argument(
        "--scope",
        dest="scopes",
        action="append",
        default=None,
        help="Key scope(s): read, write, a2a:delegate (repeatable or comma-separated)",
    )
    p_key_create.add_argument("--max-requests-per-day", type=int, default=None, help="Optional daily request cap")
    p_key_create.add_argument("--max-cost-usd", type=float, default=None, help="Optional daily USD cost cap")
    p_key_create.add_argument("--expires-days", type=int, default=None, help="Optional expiration in days (1-365)")
    p_key_create.add_argument("--json", action="store_true", help="Output raw JSON")
    p_key_create.set_defaults(func=_cmd_key_create)

    p_key_revoke = key_sub.add_parser("revoke", help="Revoke an API key by UUID")
    p_key_revoke.add_argument("key_id", help="API key UUID")
    p_key_revoke.set_defaults(func=_cmd_key_revoke)

    # mcp
    p_mcp = sub.add_parser("mcp", help="MCP client configuration helpers")
    mcp_sub = p_mcp.add_subparsers(dest="mcp_command", required=True)

    p_mcp_cfg = mcp_sub.add_parser("config", help="Print ready-to-paste MCP client configuration")
    p_mcp_cfg.add_argument(
        "--client",
        required=True,
        choices=["cursor", "claude-desktop", "claude-code"],
        help="Target MCP client",
    )
    p_mcp_cfg.add_argument("--key", default=None, help="Scoped API key (srk_...)")
    p_mcp_cfg.add_argument("--url", default=argparse.SUPPRESS, help="Atlas API base URL override")
    p_mcp_cfg.add_argument("--workspace", default=argparse.SUPPRESS, help="Optional workspace UUID header")
    p_mcp_cfg.set_defaults(func=_cmd_mcp_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"Network error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
