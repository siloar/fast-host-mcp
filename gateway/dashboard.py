"""Local dashboard and HUD endpoints."""

from __future__ import annotations

import asyncio
import http.client
import json
import mimetypes
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response

from gateway.proxy import (
    _PROXY_POOL,
    UPSTREAM_HOST,
    UPSTREAM_PATH,
    UPSTREAM_PORT,
    _proxy_sync,
)
from gateway.routing import snapshot as route_snapshot

_DASHBOARD_CSRF = secrets.token_urlsafe(24)
_FORBIDDEN_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "forwarded",
    "tailscale-user-login",
    "tailscale-user-name",
    "cf-connecting-ip",
    "true-client-ip",
)


def _is_strict_local_dashboard_req(request: Request) -> bool:
    client_ip = request.client.host if request.client else ""
    if client_ip not in {"127.0.0.1", "::1"}:
        return False
    for h in _FORBIDDEN_PROXY_HEADERS:
        if h in request.headers:
            return False
    raw_host = request.headers.get("host", "")
    host_only = (urlparse(f"http://{raw_host}").hostname or "").lower()
    if host_only not in {"127.0.0.1", "localhost", "::1"}:
        return False
    raw_origin = (request.headers.get("origin") or "").strip()
    if raw_origin:
        orig_host = (urlparse(raw_origin).hostname or "").lower()
        if orig_host not in {"127.0.0.1", "localhost", "::1"}:
            return False
    return True


def _call_upstream_dashboard_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    hdrs = {
        "Host": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Fast-Host-Channel": "dashboard",
    }
    try:
        st, _, resp_bytes = _proxy_sync("POST", UPSTREAM_PATH, hdrs, payload)
    except (ConnectionRefusedError, TimeoutError, OSError, http.client.HTTPException) as exc:
        act = arguments.get("action", "")
        if act == "hud_state":
            return {
                "ok": True,
                "restarting": True,
                "active": False,
                "in_flight": [],
                "running_bg": [],
                "recent_traces": [],
                "companion": {"mood": "idle", "phase": "热重载中", "headline": ""},
            }
        if act == "dashboard_state":
            return {
                "ok": True,
                "restarting": True,
                "in_flight": [],
                "thought_trace": [],
                "checkpoints": [],
                "bg_jobs": [],
                "pty_sessions": [],
                "py_spaces": [],
                "recent_ops": [],
                "guard_events": [],
                "telemetry": {},
            }
        return {"ok": False, "restarting": True, "error": f"Upstream 8788 restarting ({type(exc).__name__})"}
    raw = resp_bytes.decode("utf-8", errors="replace")
    rpc_obj: dict[str, Any] = {}
    try:
        rpc_obj = json.loads(raw)
    except Exception:
        for ln in raw.splitlines():
            if ln.startswith("data:"):
                try:
                    cand = json.loads(ln[5:].strip())
                    if isinstance(cand, dict) and ("result" in cand or "error" in cand):
                        rpc_obj = cand
                        break
                except Exception:
                    pass
    if st != 200 or "error" in rpc_obj:
        return {"ok": False, "http_status": st, "error": str(rpc_obj.get("error") or raw[:300])}
    res = rpc_obj.get("result") or {}
    if isinstance(res.get("structuredContent"), dict):
        return res["structuredContent"]
    for blk in res.get("content") or []:
        if isinstance(blk, dict) and blk.get("type") == "text":
            try:
                parsed = json.loads(blk.get("text", "{}"))
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                if res.get("isError"):
                    return {"ok": False, "error": blk.get("text") or "MCP action failed"}
                return {"ok": True, "text": blk.get("text", "")}
    return {"ok": False, "error": "Empty upstream MCP response"}


_DASHBOARD_HTML = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")


async def dashboard_page(request: Request) -> Response:
    if not _is_strict_local_dashboard_req(request):
        return Response("403 Forbidden: Local loopback (127.0.0.1) access only.", status_code=403)
    page = _DASHBOARD_HTML.replace("__CSRF_JSON__", json.dumps(_DASHBOARD_CSRF))
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


async def dashboard_api_state(request: Request) -> Response:
    if not _is_strict_local_dashboard_req(request):
        return JSONResponse({"ok": False, "error": "forbidden_non_local"}, status_code=403)
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(
        _PROXY_POOL, _call_upstream_dashboard_tool, "sys_info", {"action": "dashboard_state"}
    )
    if isinstance(data, dict):
        data["gateway_routes"] = route_snapshot()
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


async def dashboard_api_hud(request: Request) -> Response:
    if not _is_strict_local_dashboard_req(request):
        return JSONResponse({"ok": False, "error": "forbidden_non_local"}, status_code=403)
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(_PROXY_POOL, _call_upstream_dashboard_tool, "sys_info", {"action": "hud_state"})
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


_HUD_WEB_ROOT = (Path(__file__).resolve().parents[1] / "hud_web").resolve()
_HUD_MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".moc3": "application/octet-stream",
}


async def dashboard_hud_static(request: Request) -> Response:
    if not _is_strict_local_dashboard_req(request):
        return Response("403 Forbidden: Local loopback (127.0.0.1) access only.", status_code=403)
    rel = str(request.path_params.get("rel_path") or "index.html").lstrip("/") or "index.html"
    try:
        cand = (_HUD_WEB_ROOT / rel).resolve()
        cand.relative_to(_HUD_WEB_ROOT)
    except Exception:
        return Response("403 Forbidden", status_code=403)
    if not cand.is_file():
        return Response("404 Not Found", status_code=404)
    ext = cand.suffix.lower()
    media = _HUD_MIME_OVERRIDES.get(ext) or mimetypes.guess_type(str(cand))[0] or "application/octet-stream"
    cache_hdr = "no-store" if ext in {".html", ".css"} else "public, max-age=600"
    return FileResponse(str(cand), media_type=media, headers={"Cache-Control": cache_hdr})


async def dashboard_api_hud_stop(request: Request) -> Response:
    if not _is_strict_local_dashboard_req(request):
        return JSONResponse({"ok": False, "error": "forbidden_non_local"}, status_code=403)
    if request.headers.get("origin") or request.headers.get("x-fast-hud-client") != "native-macos-hud":
        return JSONResponse({"ok": False, "error": "forbidden_hud_origin"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    return await _stop_instance(body)


async def _stop_instance(body: dict[str, Any]) -> Response:
    instance = body.get("instance_id") if isinstance(body, dict) else None
    if not isinstance(instance, str) or not instance:
        return JSONResponse({"ok": False, "error": "需要明确的任务 ID，请刷新页面。"}, status_code=400)
    args = {"action": "stop_instance", "name": instance, "allow_outside": True}
    res = await asyncio.get_running_loop().run_in_executor(_PROXY_POOL, _call_upstream_dashboard_tool, "bg", args)
    return JSONResponse(res)


async def dashboard_api_action(request: Request) -> Response:
    if not _is_strict_local_dashboard_req(request):
        return JSONResponse({"ok": False, "error": "forbidden_non_local"}, status_code=403)
    if request.headers.get("x-dashboard-token", "") != _DASHBOARD_CSRF:
        return JSONResponse({"ok": False, "error": "invalid_csrf_token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    op = str(body.get("op", ""))
    name = str(body.get("name", ""))
    loop = asyncio.get_running_loop()
    if op == "stop_bg":
        return await _stop_instance(body)
    if op == "bg_logs":
        tl = int(body.get("tail_lines", 160))
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "bg",
            {"action": "logs", "name": name, "tail_lines": tl, "allow_outside": True},
        )
        return JSONResponse(res)
    if op == "cp_diff":
        cid = str(body.get("cp_id", ""))
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "fs",
            {"action": "diff_checkpoint", "target": cid, "allow_outside": True},
        )
        return JSONResponse(res)
    if op == "cp_rewind":
        cid = str(body.get("cp_id", ""))
        repl = "force" if body.get("force") else ""
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "fs",
            {"action": "rewind", "target": cid, "replacement": repl, "allow_outside": True},
        )
        return JSONResponse(res)
    if op == "close_pty":
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "pty_term",
            {"action": "close", "name": name, "allow_outside": True},
        )
        return JSONResponse(res)
    if op == "test_banner":
        res = await loop.run_in_executor(
            _PROXY_POOL, _call_upstream_dashboard_tool, "sys_info", {"action": "test_banner"}
        )
        return JSONResponse(res)
    return JSONResponse({"ok": False, "error": f"Unknown op: {op}"}, status_code=400)
