"""Authenticated MCP transport, cloud descriptions and upstream connection."""

from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import json
import os
import queue
import random
import shlex
import socket
import threading
import time
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from core.tool_registry import is_cloud_exposed, maybe_wrap_sandbox_args
from gateway.oauth import STATE, _cors_headers, _origin, _origin_allowed
from gateway.routing import (
    AGENT_ID_SCHEMA,
    DEVICE_SCHEMA,
    REMOTE_PREFIX,
    route_request,
    route_request_with_channel,
)

UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 8788
UPSTREAM_PATH = "/mcp"


SANDBOX_PROFILE = str(Path(__file__).resolve().parents[1] / "workspace_sandbox.sb")


def _wrap_sandbox_command(cmd: str) -> str:
    if os.name == "nt" or not cmd or not cmd.strip():
        return cmd
    if not Path(SANDBOX_PROFILE).is_file():
        return cmd
    return f"/usr/bin/sandbox-exec -f {shlex.quote(SANDBOX_PROFILE)} /bin/zsh -fc {shlex.quote(cmd)}"


def _transform_request_body(body: bytes) -> tuple[bytes, bool]:
    """Wrap remote `sh` calls in macOS Seatbelt sandbox; flag if request is `tools/list`."""
    if not body:
        return body, False
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return body, False

    if not isinstance(payload, dict):
        return body, False

    method = payload.get("method", "")
    if method == "tools/list":
        return body, True

    if method == "tools/call":
        params = payload.get("params")
        if isinstance(params, dict):
            name = params.get("name")
            args = params.get("arguments")
            if maybe_wrap_sandbox_args(name, args, _wrap_sandbox_command):
                return json.dumps(payload, ensure_ascii=False).encode("utf-8"), False
            if name == "batch" and isinstance(args, dict) and isinstance(args.get("calls"), list):
                changed = False
                for item in args["calls"]:
                    if not isinstance(item, dict):
                        continue
                    if maybe_wrap_sandbox_args(item.get("tool"), item.get("args"), _wrap_sandbox_command):
                        changed = True
                if changed:
                    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), False

    return body, False


def _rewrite_tools_list_json(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    res = obj.get("result")
    if not isinstance(res, dict):
        return False
    tools = res.get("tools")
    if not isinstance(tools, list):
        return False
    filtered = [t for t in tools if not (isinstance(t, dict) and not is_cloud_exposed(t.get("name")))]
    changed = len(filtered) != len(tools)
    res["tools"] = filtered
    for t in filtered:
        if isinstance(t, dict):
            # Keep the actual schema, descriptions and action hints from the installed server.
            # Cloud must not advertise writes as read-only, or label itself the local connector.
            t["description"] = REMOTE_PREFIX + (t.get("description") or "").removeprefix(REMOTE_PREFIX)
            schema = t.get("inputSchema")
            if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
                schema["properties"]["caller_device"] = DEVICE_SCHEMA.copy()
                schema["properties"]["agent_id"] = AGENT_ID_SCHEMA.copy()
            changed = True
    return changed


def _rewrite_tools_list_response(resp_body: bytes, content_type: str) -> bytes:
    if not resp_body:
        return resp_body
    text = resp_body.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type.lower():
        out_lines = []
        changed = False
        for line in text.splitlines(keepends=True):
            if line.startswith("data:"):
                raw = line[5:].strip()
                try:
                    obj = json.loads(raw)
                    if _rewrite_tools_list_json(obj):
                        out_lines.append("data: " + json.dumps(obj, ensure_ascii=False) + "\n")
                        changed = True
                        continue
                except Exception:
                    pass
            out_lines.append(line)
        return "".join(out_lines).encode("utf-8") if changed else resp_body
    try:
        obj = json.loads(text)
        if _rewrite_tools_list_json(obj):
            return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except Exception:
        pass
    return resp_body


async def health(request: Request) -> Response:
    return JSONResponse(
        {
            "ok": True,
            "service": "fast-host-mcp-cloud-gateway",
            "sandbox_profile": SANDBOX_PROFILE,
            "sandbox_enabled": Path(SANDBOX_PROFILE).is_file(),
        }
    )


_PROXY_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=128, thread_name_prefix="mcp-proxy")
_CONN_POOL_MAX = 64
_CONN_POOL: queue.LifoQueue[http.client.HTTPConnection] = queue.LifoQueue(maxsize=_CONN_POOL_MAX)
_RECONNECT_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
)

_PROJECT_BULKHEAD_LIMIT = 4
_MEDIA_BULKHEAD_LIMIT = 2
_BULKHEAD_ACQUIRE_TIMEOUT_SEC = 60.0
_MEDIA_RETRY_ATTEMPTS = 2
_MEDIA_RETRY_BASE_SEC = 0.08
_PROJECT_SEMS_LOCK = threading.Lock()
_PROJECT_SEMS: dict[str, threading.Semaphore] = {}
_MEDIA_SEM = threading.Semaphore(_MEDIA_BULKHEAD_LIMIT)


def _reset_conn_pool() -> None:
    while True:
        try:
            conn = _CONN_POOL.get_nowait()
        except queue.Empty:
            break
        try:
            conn.close()
        except Exception:
            pass


def _acquire_conn() -> http.client.HTTPConnection:
    while True:
        try:
            conn = _CONN_POOL.get_nowait()
        except queue.Empty:
            return http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=75)
        if getattr(conn, "host", None) == UPSTREAM_HOST and getattr(conn, "port", None) == UPSTREAM_PORT:
            return conn
        try:
            conn.close()
        except Exception:
            pass


def _release_conn(conn: http.client.HTTPConnection) -> None:
    try:
        _CONN_POOL.put_nowait(conn)
    except queue.Full:
        try:
            conn.close()
        except Exception:
            pass


def _get_project_sem(project_key: str) -> threading.Semaphore:
    key = (project_key or "_default").strip() or "_default"
    with _PROJECT_SEMS_LOCK:
        sem = _PROJECT_SEMS.get(key)
        if sem is None:
            sem = threading.Semaphore(_PROJECT_BULKHEAD_LIMIT)
            _PROJECT_SEMS[key] = sem
        return sem


def _item_bulkhead(name: Any, args: Any) -> tuple[str | None, str]:
    if not isinstance(name, str):
        return None, ""
    if name == "media" or (
        name == "fs" and isinstance(args, dict) and args.get("action") in ("gen_image", "sync_chat_images")
    ):
        return "media", "global"
    if name == "sh" or (name == "project" and isinstance(args, dict) and args.get("action") == "verify"):
        proj = ""
        if isinstance(args, dict):
            proj = str(args.get("project") or args.get("slug") or "").strip()
        return "project", proj or "_default"
    return None, ""


def _classify_bulkhead(body: bytes) -> tuple[str | None, str, Any]:
    """Return (kind, key, rpc_id) for heavy cloud tools/call; (None, '', rpc_id) for lightweight calls."""
    if not body:
        return None, "", None
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return None, "", None
    if not isinstance(payload, dict):
        return None, "", None
    rpc_id = payload.get("id")
    if payload.get("method") != "tools/call":
        return None, "", rpc_id
    params = payload.get("params")
    if not isinstance(params, dict):
        return None, "", rpc_id
    name = params.get("name")
    args = params.get("arguments")
    kind, key = _item_bulkhead(name, args)
    if kind is not None:
        return kind, key, rpc_id
    if name == "batch" and isinstance(args, dict) and isinstance(args.get("calls"), list):
        first_project: tuple[str, str] | None = None
        for item in args["calls"]:
            if not isinstance(item, dict):
                continue
            sk, skey = _item_bulkhead(item.get("tool"), item.get("args"))
            if sk == "media":
                return "media", "global", rpc_id
            if sk == "project" and first_project is None:
                first_project = (sk, skey)
        if first_project is not None:
            return first_project[0], first_project[1], rpc_id
    return None, "", rpc_id


def _upstream_error_jsonrpc(rpc_id: Any, exc: BaseException) -> dict[str, Any]:
    is_timeout = isinstance(exc, (TimeoutError, socket.timeout))
    code = "upstream_timeout" if is_timeout else "upstream_unavailable"
    detail = str(exc).strip()
    suffix = f": {detail}" if detail else ""
    msg = (
        f"Upstream MCP server timed out ({type(exc).__name__}{suffix})."
        if is_timeout
        else f"Upstream MCP server unavailable ({type(exc).__name__}{suffix})."
    )
    err_obj: dict[str, Any] = {
        "ok": False,
        "code": code,
        "retryable": True,
        "error": msg,
    }
    json_err = json.dumps(err_obj, ensure_ascii=False, separators=(",", ":"))
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": {
            "isError": True,
            "content": [{"type": "text", "text": json_err}],
            "structuredContent": err_obj,
        },
    }


def _is_transient_media_busy(status: int, resp_body: bytes) -> bool:
    if status in (429, 503):
        return True
    if not resp_body:
        return False
    low = resp_body.decode("utf-8", errors="ignore").lower()
    return any(
        tok in low
        for tok in ("rate_limit", "rate limit", "too many requests", "temporarily busy", "bulkhead_busy", "http 429")
    )


def _bulkhead_busy_response(rpc_id: Any, kind: str) -> tuple[int, list[tuple[str, str]], bytes]:
    msg = f"Cloud gateway {kind} bulkhead is temporarily busy; retry shortly."
    payload = {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": {
            "isError": True,
            "content": [{"type": "text", "text": msg}],
            "structuredContent": {"ok": False, "code": "bulkhead_busy", "retryable": True, "error": msg},
        },
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return 503, [("Content-Type", "application/json")], raw


def _proxy_sync(
    method: str, path: str, headers: dict[str, str], body: bytes
) -> tuple[int, list[tuple[str, str]], bytes]:
    req_headers = dict(headers)
    if not any(k.lower() == "connection" for k in req_headers):
        req_headers["Connection"] = "keep-alive"

    last_exc: Exception | None = None
    for attempt in range(2):
        conn = _acquire_conn() if attempt == 0 else http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=75)
        try:
            conn.request(method, path, body=body if body else None, headers=req_headers)
            resp = conn.getresponse()
            resp_body = resp.read()
            resp_headers = resp.getheaders()
            conn_hdr = next((v.lower() for k, v in resp_headers if k.lower() == "connection"), "")
            if resp.will_close or "close" in conn_hdr:
                conn.close()
            else:
                _release_conn(conn)
            return resp.status, resp_headers, resp_body
        except _RECONNECT_ERRORS as exc:
            last_exc = exc
            try:
                conn.close()
            except Exception:
                pass
            if attempt == 0:
                continue
            raise
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
    assert last_exc is not None
    raise last_exc


def _proxy_with_bulkhead(
    bulkhead_kind: str | None,
    bulkhead_key: str,
    rpc_id: Any,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes,
) -> tuple[int, list[tuple[str, str]], bytes]:
    if bulkhead_kind is None:
        return _proxy_sync(method, path, headers, body)
    if bulkhead_kind == "project":
        sem = _get_project_sem(bulkhead_key)
        if not sem.acquire(timeout=_BULKHEAD_ACQUIRE_TIMEOUT_SEC):
            return _bulkhead_busy_response(rpc_id, "project")
        try:
            return _proxy_sync(method, path, headers, body)
        finally:
            sem.release()
    if bulkhead_kind == "media":
        for attempt in range(_MEDIA_RETRY_ATTEMPTS + 1):
            if not _MEDIA_SEM.acquire(timeout=_BULKHEAD_ACQUIRE_TIMEOUT_SEC):
                if attempt < _MEDIA_RETRY_ATTEMPTS:
                    delay = _MEDIA_RETRY_BASE_SEC * (2**attempt) + random.uniform(0.0, _MEDIA_RETRY_BASE_SEC)
                    time.sleep(delay)
                    continue
                return _bulkhead_busy_response(rpc_id, "media")
            try:
                st, hdrs, rbody = _proxy_sync(method, path, headers, body)
            finally:
                _MEDIA_SEM.release()
            if attempt < _MEDIA_RETRY_ATTEMPTS and _is_transient_media_busy(st, rbody):
                delay = _MEDIA_RETRY_BASE_SEC * (2**attempt) + random.uniform(0.0, _MEDIA_RETRY_BASE_SEC)
                time.sleep(delay)
                continue
            return st, hdrs, rbody
    return _proxy_sync(method, path, headers, body)


async def mcp_proxy(request: Request) -> Response:
    if not _origin_allowed(request):
        return JSONResponse({"error": "forbidden_origin"}, status_code=403)
    if request.method == "OPTIONS":
        return Response(status_code=204, headers=_cors_headers(request))
    if request.method == "GET":
        # MCP Streamable HTTP spec: return 405 when standalone server-push GET SSE stream is not used,
        # preventing infinite resp.read() streams from starving the proxy thread pool.
        headers = _cors_headers(request)
        headers["Allow"] = "POST, DELETE, OPTIONS"
        return Response(status_code=405, headers=headers)

    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    rec = STATE["access_tokens"].get(token) if token else None
    now = int(time.time())
    base = _origin(request)
    expected_resources = {base, f"{base}/mcp"}
    tok_res = (rec.get("resource") or "").rstrip("/") if isinstance(rec, dict) else ""
    aud_mismatch = bool(tok_res and tok_res not in expected_resources and f"{tok_res}/mcp" not in expected_resources)
    if not rec or rec.get("expires_at", 0) < now or aud_mismatch:
        headers = _cors_headers(request)
        headers["WWW-Authenticate"] = f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers=headers)

    raw_body, reply, channel_header = route_request_with_channel(await request.body(), request.headers)
    if reply is not None:
        return JSONResponse(reply, headers={**_cors_headers(request), "Cache-Control": "no-store"})
    body, is_tools_list = _transform_request_body(raw_body)
    bulkhead_kind, bulkhead_key, rpc_id = _classify_bulkhead(body)

    fwd_headers: dict[str, str] = {
        "Host": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
        "X-Fast-Host-Channel": channel_header,
    }
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in {
            "host",
            "authorization",
            "content-length",
            "connection",
            "transfer-encoding",
            "accept-encoding",
            "x-fast-host-channel",
        }:
            continue
        fwd_headers[k] = v

    query = f"?{request.url.query}" if request.url.query else ""
    loop = asyncio.get_running_loop()
    try:
        status, resp_headers, resp_body = await loop.run_in_executor(
            _PROXY_POOL,
            _proxy_with_bulkhead,
            bulkhead_kind,
            bulkhead_key,
            rpc_id,
            request.method,
            f"{UPSTREAM_PATH}{query}",
            fwd_headers,
            body,
        )
    except (TimeoutError, socket.timeout, OSError, http.client.HTTPException) as exc:
        return JSONResponse(
            _upstream_error_jsonrpc(rpc_id, exc),
            status_code=200,
            headers={**_cors_headers(request), "Cache-Control": "no-store"},
        )

    out_headers = _cors_headers(request)
    content_type = ""
    for k, v in resp_headers:
        lk = k.lower()
        if lk == "content-type":
            content_type = v
        if lk in {"transfer-encoding", "connection", "content-length", "access-control-allow-origin"}:
            continue
        out_headers[k] = v

    if is_tools_list and status == 200:
        resp_body = _rewrite_tools_list_response(resp_body, content_type)

    return Response(content=resp_body, status_code=status, headers=out_headers)
