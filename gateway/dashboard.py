"""Local dashboard endpoints."""

from __future__ import annotations

import asyncio
import ctypes
import http.client
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from core.projects import (
    archive_project,
    bind_conversation_project,
    build_project_bridge_brief,
    canonicalize_conv_id,
    clear_active_project,
    clear_pending_new_chat,
    create_project,
    delete_project,
    extract_active_chat_title,
    get_active_project,
    get_active_project_slug,
    get_catalog_title_index,
    get_conversation_project,
    get_overlay_tree_snapshot,
    get_project,
    get_project_todos_summary,
    get_sidebar_selected_project,
    link_project,
    list_catalog_conversations,
    list_conversation_projects,
    list_project_conversations,
    list_projects,
    match_active_conv_id,
    pin_project,
    prepare_new_chat_project,
    prune_empty_projects,
    rename_conversation_title,
    scan_projects,
    set_active_project,
    set_sidebar_selected_project,
    todo_op,
    unbind_conversation_project,
    upsert_conv_catalog,
)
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


def _call_upstream_dashboard_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    channel: str = "dashboard",
) -> dict[str, Any]:
    eff_channel = (channel or "dashboard").strip() or "dashboard"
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
        "X-Fast-Host-Channel": eff_channel,
    }
    try:
        st, _, resp_bytes = _proxy_sync("POST", UPSTREAM_PATH, hdrs, payload)
    except (ConnectionRefusedError, TimeoutError, OSError, http.client.HTTPException) as exc:
        act = arguments.get("action", "")
        if act == "dashboard_state":
            return {
                "ok": True,
                "restarting": True,
                "active_project": None,
                "projects": [],
                "active_todos": [],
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
    if not secrets.compare_digest(request.headers.get("x-dashboard-token", ""), _DASHBOARD_CSRF):
        return JSONResponse({"ok": False, "error": "invalid_csrf_token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    op = str(body.get("op", ""))
    name = str(body.get("name", ""))
    loop = asyncio.get_running_loop()
    if op == "stop_bg":
        return await _stop_instance(body)
    if op == "bg_logs":
        raw_tl = body.get("tail_lines", 160)
        if raw_tl is None or raw_tl == "":
            tl = 160
        elif isinstance(raw_tl, bool):
            return JSONResponse({"ok": False, "error": "invalid_tail_lines"}, status_code=400)
        else:
            try:
                tl = max(1, min(int(raw_tl), 5000))
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "invalid_tail_lines"}, status_code=400)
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
    if op == "project_select":
        slug = str(body.get("slug", "")).strip()
        if not slug:
            args: dict[str, Any] = {"action": "select", "slug": "", "target": "clear"}
        else:
            args = {"action": "select", "slug": slug}
        res = await loop.run_in_executor(_PROXY_POOL, _call_upstream_dashboard_tool, "project", args)
        return JSONResponse(res)
    if op == "project_link":
        path_val = str(body.get("path", "")).strip()
        if not path_val:
            return JSONResponse(
                {"ok": False, "code": "invalid_project_path", "error": "path is required"}, status_code=400
            )
        slug = str(body.get("slug", "")).strip()
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "project",
            {"action": "link", "path": path_val, "slug": slug},
        )
        return JSONResponse(res)
    if op == "project_scan":
        path_val = str(body.get("path", "")).strip()
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "project",
            {"action": "scan", "path": path_val},
        )
        return JSONResponse(res)
    if op == "project_pin":
        slug = str(body.get("slug", "")).strip()
        if not slug:
            return JSONResponse({"ok": False, "code": "invalid_slug", "error": "slug is required"}, status_code=400)
        raw_target = str(body.get("target", "")).strip().lower()
        if (
            bool(body.get("unpin"))
            or (body.get("pinned") is False)
            or raw_target in ("unpin", "false", "0", "off", "no")
        ):
            pin_target = "unpin"
        elif (
            (body.get("pinned") is True)
            or (body.get("unpin") is False)
            or raw_target in ("pin", "true", "1", "on", "yes")
        ):
            pin_target = "pin"
        else:
            pin_target = ""
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "project",
            {"action": "pin", "slug": slug, "target": pin_target},
        )
        return JSONResponse(res)
    if op == "project_archive":
        slug = str(body.get("slug", "")).strip()
        if not slug:
            return JSONResponse({"ok": False, "code": "invalid_slug", "error": "slug is required"}, status_code=400)
        unarchive = (
            bool(body.get("unarchive"))
            or (body.get("archived") is False)
            or str(body.get("target", "")).strip().lower() == "unarchive"
        )
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "project",
            {"action": "archive", "slug": slug, "target": "unarchive" if unarchive else ""},
        )
        return JSONResponse(res)
    if op == "project_todo":
        slug = str(body.get("slug", "")).strip()
        sub = str(body.get("sub") or body.get("query") or "list").strip()
        content = str(body.get("content", ""))
        target = str(body.get("target", "")).strip()
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "project",
            {"action": "todo", "slug": slug, "query": sub, "content": content, "target": target},
        )
        return JSONResponse(res)
    if op == "project_verify":
        slug = str(body.get("slug", "")).strip()
        kind = str(body.get("kind") or body.get("query") or "auto").strip()
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "project",
            {"action": "verify", "slug": slug, "query": kind},
        )
        return JSONResponse(res)
    return JSONResponse({"ok": False, "error": f"Unknown op: {op}"}, status_code=400)


_OVERLAY_TOKEN_LOCK = threading.Lock()

_BRIDGE_STATE_LOCK = threading.Lock()
_BRIDGE_STATE_CACHE: tuple[str, int, int, dict[str, Any]] | None = None
_BRIDGE_STATE_MAX_AGE = 600.0

_LAST_AX_TITLE_LOCK = threading.Lock()
_LAST_AX_TITLE_STATE: tuple[float, int, str, str] | None = None

_LAYOUT_CACHE_LOCK = threading.Lock()
_LAYOUT_CACHE: dict[int, tuple[float, dict[str, Any]]] = {}
_LAYOUT_INFLIGHT: dict[int, threading.Event] = {}
_LAYOUT_COALESCE_TTL = 0.035
_LAYOUT_STALE_TTL = 2.0
_LAYOUT_WAIT_TIMEOUT = 0.12
_LAYOUT_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="gemini-ax-layout")

_AX_BRIDGE_LOCK = threading.Lock()
_AX_BRIDGE: Any = None
_AX_MAX_DEPTH = 4
_AX_MAX_CHILDREN = 12
_CF_STRING_ENCODING_UTF8 = 0x08000100
_AX_VALUE_TYPE_CGPOINT = 1
_AX_VALUE_TYPE_CGSIZE = 2
_AX_VALUE_TYPE_CGRECT = 3


def _bridge_state_path() -> Path:
    env_p = os.environ.get("FAST_HOST_BRIDGE_STATE_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if os.name == "nt" or sys.platform == "win32":
        return Path(tempfile.gettempdir()) / "gemini-rpc-bridge-state.json"
    return Path("/tmp/gemini-rpc-bridge-state.json")


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_bridge_live_state() -> dict[str, Any]:
    """Read mtime-cached live gRPC bridge state with PID liveness and staleness checks."""
    global _BRIDGE_STATE_CACHE
    offline = {
        "bridge_online": False,
        "busy_conv_ids": [],
        "last_active_conv_id": "",
        "last_active_ts": 0.0,
        "in_flight_count": 0,
    }
    state_path = _bridge_state_path()
    try:
        st = state_path.stat()
    except OSError:
        return offline
    path_key = str(state_path)
    mtime_ns = int(st.st_mtime_ns)
    size = int(st.st_size)

    raw_obj: dict[str, Any] | None = None
    with _BRIDGE_STATE_LOCK:
        if (
            _BRIDGE_STATE_CACHE is not None
            and _BRIDGE_STATE_CACHE[0] == path_key
            and _BRIDGE_STATE_CACHE[1] == mtime_ns
            and _BRIDGE_STATE_CACHE[2] == size
        ):
            raw_obj = _BRIDGE_STATE_CACHE[3]

    if raw_obj is None:
        try:
            parsed = json.loads(state_path.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(parsed, dict):
                return offline
            raw_obj = parsed
        except Exception:
            return offline
        with _BRIDGE_STATE_LOCK:
            _BRIDGE_STATE_CACHE = (path_key, mtime_ns, size, raw_obj)

    try:
        pid = int(raw_obj.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    try:
        updated_ts = float(raw_obj.get("updated_ts") or 0.0)
    except (TypeError, ValueError):
        updated_ts = 0.0

    now = time.time()
    bridge_online = bool(
        pid > 0
        and updated_ts > 0.0
        and (now - updated_ts) < _BRIDGE_STATE_MAX_AGE
        and _is_pid_alive(pid)
    )
    if not bridge_online:
        return offline

    raw_busy = raw_obj.get("busy_conv_ids")
    busy_ids: list[str] = []
    seen_busy: set[str] = set()
    if isinstance(raw_busy, list):
        for item in raw_busy:
            cid = canonicalize_conv_id(str(item or "").strip())
            if cid and cid not in seen_busy:
                seen_busy.add(cid)
                busy_ids.append(cid)

    raw_last = str(raw_obj.get("last_active_conv_id") or "").strip()
    last_active = canonicalize_conv_id(raw_last) if raw_last else ""
    try:
        last_active_ts = float(raw_obj.get("last_active_ts") or 0.0)
    except (TypeError, ValueError):
        last_active_ts = 0.0
    try:
        in_flight_count = int(raw_obj.get("in_flight_count") or len(busy_ids))
    except (TypeError, ValueError):
        in_flight_count = len(busy_ids)

    return {
        "bridge_online": True,
        "busy_conv_ids": busy_ids,
        "last_active_conv_id": last_active,
        "last_active_ts": last_active_ts,
        "in_flight_count": max(in_flight_count, len(busy_ids)),
    }


def _record_last_ax_title(pid: int, raw_title: str, active_chat_title: str) -> None:
    global _LAST_AX_TITLE_STATE
    with _LAST_AX_TITLE_LOCK:
        _LAST_AX_TITLE_STATE = (time.monotonic(), pid, raw_title, active_chat_title)


def _get_recent_ax_window_title(max_age: float = 30.0) -> str:
    with _LAST_AX_TITLE_LOCK:
        st = _LAST_AX_TITLE_STATE
    if st is None:
        return ""
    if (time.monotonic() - st[0]) > max_age:
        return ""
    return st[2]


def _rect_dict(fr: tuple[float, float, float, float] | None) -> dict[str, float] | None:
    if fr is None:
        return None
    return {
        "x": round(fr[0], 2),
        "y": round(fr[1], 2),
        "w": round(fr[2], 2),
        "h": round(fr[3], 2),
    }


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


class _MacAXBridge:
    """Lightweight ctypes wrapper over macOS CoreFoundation/ApplicationServices AX APIs."""

    def __init__(self) -> None:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")

        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFRetain.argtypes = [ctypes.c_void_p]
        cf.CFRetain.restype = ctypes.c_void_p
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringGetTypeID.argtypes = []
        cf.CFStringGetTypeID.restype = ctypes.c_ulong
        cf.CFStringGetLength.argtypes = [ctypes.c_void_p]
        cf.CFStringGetLength.restype = ctypes.c_long
        cf.CFStringGetMaximumSizeForEncoding.argtypes = [ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetMaximumSizeForEncoding.restype = ctypes.c_long
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_ubyte
        cf.CFBooleanGetTypeID.argtypes = []
        cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFBooleanGetValue.restype = ctypes.c_ubyte
        cf.CFArrayGetTypeID.argtypes = []
        cf.CFArrayGetTypeID.restype = ctypes.c_ulong
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p

        ax.AXIsProcessTrusted.argtypes = []
        ax.AXIsProcessTrusted.restype = ctypes.c_ubyte
        ax.AXUIElementCreateApplication.argtypes = [ctypes.c_int32]
        ax.AXUIElementCreateApplication.restype = ctypes.c_void_p
        ax.AXUIElementCopyAttributeValue.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ax.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
        ax.AXUIElementGetTypeID.argtypes = []
        ax.AXUIElementGetTypeID.restype = ctypes.c_ulong
        ax.AXValueGetTypeID.argtypes = []
        ax.AXValueGetTypeID.restype = ctypes.c_ulong
        ax.AXValueGetValue.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
        ax.AXValueGetValue.restype = ctypes.c_ubyte
        if hasattr(ax, "AXUIElementSetMessagingTimeout"):
            ax.AXUIElementSetMessagingTimeout.argtypes = [ctypes.c_void_p, ctypes.c_float]
            ax.AXUIElementSetMessagingTimeout.restype = ctypes.c_int32
            self._has_timeout = True
        else:
            self._has_timeout = False

        self.cf = cf
        self.ax = ax
        self.type_str = int(cf.CFStringGetTypeID())
        self.type_bool = int(cf.CFBooleanGetTypeID())
        self.type_arr = int(cf.CFArrayGetTypeID())
        self.type_el = int(ax.AXUIElementGetTypeID())
        self.type_val = int(ax.AXValueGetTypeID())
        self.keys: dict[str, int] = {
            name: int(cf.CFStringCreateWithCString(None, name.encode("utf-8"), _CF_STRING_ENCODING_UTF8))
            for name in (
                "AXFocusedWindow",
                "AXMainWindow",
                "AXWindows",
                "AXRole",
                "AXSubrole",
                "AXTitle",
                "AXMinimized",
                "AXFullScreen",
                "AXFrontmost",
                "AXIdentifier",
                "AXFrame",
                "AXPosition",
                "AXSize",
                "AXChildren",
            )
        }

    def is_trusted(self) -> bool:
        return bool(self.ax.AXIsProcessTrusted())

    def copy_attr(self, el: int, key_ref: int) -> int | None:
        out = ctypes.c_void_p()
        if self.ax.AXUIElementCopyAttributeValue(el, key_ref, ctypes.byref(out)) == 0 and out.value:
            return int(out.value)
        return None

    def get_str(self, el: int, key_ref: int) -> str:
        ref = self.copy_attr(el, key_ref)
        if not ref:
            return ""
        try:
            if int(self.cf.CFGetTypeID(ref)) != self.type_str:
                return ""
            length = int(self.cf.CFStringGetLength(ref))
            if length <= 0:
                return ""
            max_sz = int(self.cf.CFStringGetMaximumSizeForEncoding(length, _CF_STRING_ENCODING_UTF8))
            if max_sz < 0:
                return ""
            buf = ctypes.create_string_buffer(max_sz + 1)
            if self.cf.CFStringGetCString(ref, buf, max_sz + 1, _CF_STRING_ENCODING_UTF8):
                return buf.value.decode("utf-8", errors="replace")
            return ""
        finally:
            self.cf.CFRelease(ref)

    def get_bool(self, el: int, key_ref: int) -> bool:
        ref = self.copy_attr(el, key_ref)
        if not ref:
            return False
        try:
            return int(self.cf.CFGetTypeID(ref)) == self.type_bool and bool(self.cf.CFBooleanGetValue(ref))
        finally:
            self.cf.CFRelease(ref)

    def get_frame(self, el: int) -> tuple[float, float, float, float] | None:
        ref = self.copy_attr(el, self.keys["AXFrame"])
        if ref:
            try:
                if int(self.cf.CFGetTypeID(ref)) == self.type_val:
                    rect = _CGRect()
                    if self.ax.AXValueGetValue(ref, _AX_VALUE_TYPE_CGRECT, ctypes.byref(rect)):
                        return (
                            float(rect.origin.x),
                            float(rect.origin.y),
                            float(rect.size.width),
                            float(rect.size.height),
                        )
            finally:
                self.cf.CFRelease(ref)
        pos_ref = self.copy_attr(el, self.keys["AXPosition"])
        size_ref = self.copy_attr(el, self.keys["AXSize"])
        try:
            if (
                pos_ref
                and size_ref
                and int(self.cf.CFGetTypeID(pos_ref)) == self.type_val
                and int(self.cf.CFGetTypeID(size_ref)) == self.type_val
            ):
                pt = _CGPoint()
                sz = _CGSize()
                if self.ax.AXValueGetValue(
                    pos_ref, _AX_VALUE_TYPE_CGPOINT, ctypes.byref(pt)
                ) and self.ax.AXValueGetValue(size_ref, _AX_VALUE_TYPE_CGSIZE, ctypes.byref(sz)):
                    return (float(pt.x), float(pt.y), float(sz.width), float(sz.height))
        finally:
            if pos_ref:
                self.cf.CFRelease(pos_ref)
            if size_ref:
                self.cf.CFRelease(size_ref)
        return None

    def _pick_window(self, ax_app: int) -> tuple[int, tuple[float, float, float, float]] | None:
        fallback_win: int | None = None
        fallback_frame: tuple[float, float, float, float] | None = None
        try:
            for attr_name in ("AXFocusedWindow", "AXMainWindow"):
                cand = self.copy_attr(ax_app, self.keys[attr_name])
                if not cand:
                    continue
                if int(self.cf.CFGetTypeID(cand)) != self.type_el:
                    self.cf.CFRelease(cand)
                    continue
                fr = self.get_frame(cand)
                subrole = self.get_str(cand, self.keys["AXSubrole"])
                if fr is not None and fr[2] > 0.0 and fr[3] > 0.0:
                    if subrole == "AXStandardWindow":
                        if fallback_win:
                            self.cf.CFRelease(fallback_win)
                            fallback_win = None
                        return cand, fr
                    if fallback_win is None:
                        fallback_win = cand
                        fallback_frame = fr
                        continue
                self.cf.CFRelease(cand)

            wins_arr = self.copy_attr(ax_app, self.keys["AXWindows"])
            if wins_arr:
                try:
                    if int(self.cf.CFGetTypeID(wins_arr)) == self.type_arr:
                        cnt = min(int(self.cf.CFArrayGetCount(wins_arr)), 24)
                        best_item: int | None = None
                        best_frame: tuple[float, float, float, float] | None = None
                        best_area = -1.0
                        for idx in range(cnt):
                            item = self.cf.CFArrayGetValueAtIndex(wins_arr, idx)
                            if not item or int(self.cf.CFGetTypeID(item)) != self.type_el:
                                continue
                            if self.get_str(int(item), self.keys["AXSubrole"]) != "AXStandardWindow":
                                continue
                            fr = self.get_frame(int(item))
                            if fr is None or fr[2] <= 0.0 or fr[3] <= 0.0:
                                continue
                            area = fr[2] * fr[3]
                            if area > best_area:
                                best_area = area
                                best_item = int(item)
                                best_frame = fr
                        if best_item is not None and best_frame is not None:
                            self.cf.CFRetain(best_item)
                            if fallback_win:
                                self.cf.CFRelease(fallback_win)
                                fallback_win = None
                            return best_item, best_frame
                finally:
                    self.cf.CFRelease(wins_arr)

            if fallback_win is not None and fallback_frame is not None:
                win_out = fallback_win
                fallback_win = None
                return win_out, fallback_frame
            return None
        except Exception:
            if fallback_win:
                self.cf.CFRelease(fallback_win)
            raise

    def _scan_header_buttons(
        self,
        container_el: int,
        max_children: int = 4,
    ) -> tuple[tuple[float, float, float, float] | None, tuple[float, float, float, float] | None]:
        """Scan up to max_children direct children for sidebar_header_search & sidebar_toggle buttons."""
        ch = self.copy_attr(container_el, self.keys["AXChildren"])
        if not ch:
            return None, None
        search_fr: tuple[float, float, float, float] | None = None
        toggle_fr: tuple[float, float, float, float] | None = None
        try:
            if int(self.cf.CFGetTypeID(ch)) != self.type_arr:
                return None, None
            cnt = min(int(self.cf.CFArrayGetCount(ch)), max_children)
            for idx in range(cnt):
                item = self.cf.CFArrayGetValueAtIndex(ch, idx)
                if not item or int(self.cf.CFGetTypeID(item)) != self.type_el:
                    continue
                item_id = int(item)
                role = self.get_str(item_id, self.keys["AXRole"])
                if role == "AXOutline":
                    continue
                if role == "AXButton":
                    ident = self.get_str(item_id, self.keys["AXIdentifier"])
                    if ident == "sidebar_header_search" and search_fr is None:
                        search_fr = self.get_frame(item_id)
                    elif ident == "sidebar_toggle" and toggle_fr is None:
                        toggle_fr = self.get_frame(item_id)
                    if search_fr is not None and toggle_fr is not None:
                        break
            return search_fr, toggle_fr
        finally:
            self.cf.CFRelease(ch)

    def _inspect_split_group(
        self,
        split_el: int,
        split_depth: int,
        win_x: float,
        win_w: float,
    ) -> dict[str, Any]:
        ch = self.copy_attr(split_el, self.keys["AXChildren"])
        empty_info: dict[str, Any] = {
            "sidebar_open": False,
            "sidebar_x": round(win_x, 2),
            "sidebar_w": 0.0,
            "splitter_x": 0.0,
            "sidebar_fr": None,
            "splitter_fr": None,
            "search_fr": None,
            "toggle_fr": None,
        }
        if not ch:
            return empty_info
        try:
            if int(self.cf.CFGetTypeID(ch)) != self.type_arr:
                return empty_info
            cnt = min(int(self.cf.CFArrayGetCount(ch)), _AX_MAX_CHILDREN)
            max_sb_w = win_w * 0.55
            sidebar_cand: tuple[float, float, float, float] | None = None
            sidebar_el: int | None = None
            splitter_fr: tuple[float, float, float, float] | None = None
            fallback_groups: list[int] = []

            for idx in range(cnt):
                item = self.cf.CFArrayGetValueAtIndex(ch, idx)
                if not item or int(self.cf.CFGetTypeID(item)) != self.type_el:
                    continue
                item_id = int(item)
                role = self.get_str(item_id, self.keys["AXRole"])
                if role == "AXOutline":
                    continue
                if role == "AXSplitter":
                    fr = self.get_frame(item_id)
                    if fr is not None and fr[3] >= fr[2] and (fr[0] - win_x) <= max_sb_w:
                        if splitter_fr is None or fr[0] < splitter_fr[0]:
                            splitter_fr = fr
                elif role in ("AXGroup", "AXScrollArea"):
                    fr = self.get_frame(item_id)
                    if (
                        fr is not None
                        and fr[0] <= win_x + 24.0
                        and 120.0 <= fr[2] <= max_sb_w
                        and fr[3] >= 120.0
                    ):
                        if sidebar_cand is None or fr[0] < sidebar_cand[0]:
                            sidebar_cand = fr
                            sidebar_el = item_id
                    elif role == "AXGroup":
                        fallback_groups.append(item_id)

            search_fr: tuple[float, float, float, float] | None = None
            toggle_fr: tuple[float, float, float, float] | None = None

            if sidebar_el is not None:
                search_fr, toggle_fr = self._scan_header_buttons(sidebar_el, max_children=4)

            if sidebar_cand is None and split_depth + 2 <= _AX_MAX_DEPTH:
                for grp in fallback_groups:
                    gch = self.copy_attr(grp, self.keys["AXChildren"])
                    if not gch:
                        continue
                    try:
                        if int(self.cf.CFGetTypeID(gch)) != self.type_arr:
                            continue
                        gcnt = min(int(self.cf.CFArrayGetCount(gch)), _AX_MAX_CHILDREN)
                        for j in range(gcnt):
                            gitem = self.cf.CFArrayGetValueAtIndex(gch, j)
                            if not gitem or int(self.cf.CFGetTypeID(gitem)) != self.type_el:
                                continue
                            gitem_id = int(gitem)
                            grole = self.get_str(gitem_id, self.keys["AXRole"])
                            if grole == "AXOutline":
                                continue
                            if grole == "AXButton" and (search_fr is None or toggle_fr is None):
                                ident = self.get_str(gitem_id, self.keys["AXIdentifier"])
                                if ident == "sidebar_header_search" and search_fr is None:
                                    search_fr = self.get_frame(gitem_id)
                                elif ident == "sidebar_toggle" and toggle_fr is None:
                                    toggle_fr = self.get_frame(gitem_id)
                            elif grole in ("AXScrollArea", "AXGroup"):
                                gfr = self.get_frame(gitem_id)
                                if (
                                    gfr is not None
                                    and gfr[0] <= win_x + 24.0
                                    and 120.0 <= gfr[2] <= max_sb_w
                                    and gfr[3] >= 120.0
                                ):
                                    if sidebar_cand is None or gfr[0] < sidebar_cand[0]:
                                        sidebar_cand = gfr
                                        if search_fr is None and toggle_fr is None:
                                            search_fr, toggle_fr = self._scan_header_buttons(gitem_id, max_children=4)
                    finally:
                        self.cf.CFRelease(gch)
            elif search_fr is None and toggle_fr is None:
                # Sidebar collapsed or header buttons moved to content group
                for grp in fallback_groups[:2]:
                    s_cand, t_cand = self._scan_header_buttons(grp, max_children=4)
                    if search_fr is None:
                        search_fr = s_cand
                    if toggle_fr is None:
                        toggle_fr = t_cand
                    if search_fr is not None and toggle_fr is not None:
                        break

            splitter_x = splitter_fr[0] if splitter_fr is not None else None
            splitter_ok = (splitter_x is None) or ((splitter_x - win_x) >= 120.0)
            splitter_out = round(splitter_x, 2) if splitter_x is not None else 0.0
            if sidebar_cand is not None and splitter_ok:
                if splitter_x is not None and 120.0 <= (splitter_x - win_x) <= max_sb_w:
                    eff_w = splitter_x - win_x
                else:
                    eff_w = sidebar_cand[2]
                return {
                    "sidebar_open": True,
                    "sidebar_x": round(sidebar_cand[0], 2),
                    "sidebar_w": round(eff_w, 2),
                    "splitter_x": splitter_out,
                    "sidebar_fr": sidebar_cand,
                    "splitter_fr": splitter_fr,
                    "search_fr": search_fr,
                    "toggle_fr": toggle_fr,
                }
            return {
                "sidebar_open": False,
                "sidebar_x": round(win_x, 2),
                "sidebar_w": 0.0,
                "splitter_x": splitter_out,
                "sidebar_fr": None,
                "splitter_fr": splitter_fr,
                "search_fr": search_fr,
                "toggle_fr": toggle_fr,
            }
        finally:
            self.cf.CFRelease(ch)

    def _find_and_inspect_split_group(
        self,
        el: int,
        depth: int,
        win_x: float,
        win_w: float,
    ) -> dict[str, Any] | None:
        if depth >= _AX_MAX_DEPTH:
            return None
        ch = self.copy_attr(el, self.keys["AXChildren"])
        if not ch:
            return None
        try:
            if int(self.cf.CFGetTypeID(ch)) != self.type_arr:
                return None
            cnt = min(int(self.cf.CFArrayGetCount(ch)), _AX_MAX_CHILDREN)
            for idx in range(cnt):
                item = self.cf.CFArrayGetValueAtIndex(ch, idx)
                if not item or int(self.cf.CFGetTypeID(item)) != self.type_el:
                    continue
                item_id = int(item)
                role = self.get_str(item_id, self.keys["AXRole"])
                if role == "AXOutline":
                    continue
                if role == "AXSplitGroup":
                    return self._inspect_split_group(item_id, depth + 1, win_x, win_w)
                if role in ("AXGroup", "AXWindow") and (depth + 1) < _AX_MAX_DEPTH:
                    found = self._find_and_inspect_split_group(item_id, depth + 1, win_x, win_w)
                    if found is not None:
                        return found
            return None
        finally:
            self.cf.CFRelease(ch)

    def _inspect_window_layout(
        self,
        win: int,
        win_x: float,
        win_w: float,
    ) -> tuple[dict[str, Any] | None, tuple[float, float, float, float] | None]:
        """Inspect AXWindow direct children in one pass for AXSplitGroup and AXToolbar."""
        ch = self.copy_attr(win, self.keys["AXChildren"])
        if not ch:
            return None, None
        split_info: dict[str, Any] | None = None
        toolbar_fr: tuple[float, float, float, float] | None = None
        toolbar_el: int | None = None
        try:
            if int(self.cf.CFGetTypeID(ch)) != self.type_arr:
                return None, None
            cnt = min(int(self.cf.CFArrayGetCount(ch)), _AX_MAX_CHILDREN)
            for idx in range(cnt):
                item = self.cf.CFArrayGetValueAtIndex(ch, idx)
                if not item or int(self.cf.CFGetTypeID(item)) != self.type_el:
                    continue
                item_id = int(item)
                role = self.get_str(item_id, self.keys["AXRole"])
                if role == "AXOutline":
                    continue
                if role == "AXToolbar" and toolbar_fr is None:
                    toolbar_fr = self.get_frame(item_id)
                    toolbar_el = item_id
                elif role == "AXSplitGroup" and split_info is None:
                    split_info = self._inspect_split_group(item_id, 1, win_x, win_w)
                elif role in ("AXGroup", "AXWindow") and split_info is None:
                    split_info = self._find_and_inspect_split_group(item_id, 1, win_x, win_w)
                if split_info is not None and toolbar_fr is not None:
                    break
            # Fallback button scan in AXToolbar (e.g., sidebar collapsed moves toggle button to toolbar)
            if toolbar_el is not None:
                need_search = split_info is None or split_info.get("search_fr") is None
                need_toggle = split_info is None or split_info.get("toggle_fr") is None
                if need_search or need_toggle:
                    ts_fr, tt_fr = self._scan_header_buttons(toolbar_el, max_children=8)
                    if split_info is None and (ts_fr is not None or tt_fr is not None):
                        split_info = {
                            "sidebar_open": False,
                            "sidebar_x": round(win_x, 2),
                            "sidebar_w": 0.0,
                            "splitter_x": 0.0,
                            "sidebar_fr": None,
                            "splitter_fr": None,
                            "search_fr": ts_fr,
                            "toggle_fr": tt_fr,
                        }
                    elif split_info is not None:
                        if split_info.get("search_fr") is None and ts_fr is not None:
                            split_info["search_fr"] = ts_fr
                        if split_info.get("toggle_fr") is None and tt_fr is not None:
                            split_info["toggle_fr"] = tt_fr
            return split_info, toolbar_fr
        finally:
            self.cf.CFRelease(ch)

    def read_sidebar_layout(self, pid: int) -> dict[str, Any]:
        if not self.is_trusted():
            return {"ok": False, "trusted": False}
        ax_app = self.ax.AXUIElementCreateApplication(ctypes.c_int32(pid))
        if not ax_app:
            return {"ok": False, "trusted": True}
        win: int | None = None
        try:
            if self._has_timeout:
                self.ax.AXUIElementSetMessagingTimeout(ax_app, ctypes.c_float(0.08))
            is_frontmost = self.get_bool(int(ax_app), self.keys["AXFrontmost"])
            picked = self._pick_window(int(ax_app))
            if picked is None:
                return {"ok": False, "trusted": True, "error": "no_window", "is_frontmost": is_frontmost}
            win, wframe = picked
            win_x, win_y, win_w, win_h = wframe
            title = self.get_str(win, self.keys["AXTitle"])
            minimized = self.get_bool(win, self.keys["AXMinimized"])
            fullscreen = self.get_bool(win, self.keys["AXFullScreen"])
            split_info, toolbar_fr = self._inspect_window_layout(win, win_x, win_w)
            if split_info is not None:
                sidebar_open = bool(split_info["sidebar_open"])
                sidebar_x = float(split_info["sidebar_x"])
                sidebar_w = float(split_info["sidebar_w"])
                splitter_x = float(split_info["splitter_x"])
                sidebar_fr = split_info.get("sidebar_fr")
                splitter_fr = split_info.get("splitter_fr")
                search_fr = split_info.get("search_fr")
                toggle_fr = split_info.get("toggle_fr")
            else:
                sidebar_open, sidebar_x, sidebar_w, splitter_x = False, round(win_x, 2), 0.0, 0.0
                sidebar_fr = None
                splitter_fr = None
                search_fr = None
                toggle_fr = None

            toolbar_h = round(toolbar_fr[3], 2) if toolbar_fr is not None else 0.0
            splitter_y = round(splitter_fr[1], 2) if splitter_fr is not None else 0.0
            top_candidates: list[float] = []
            if toolbar_h > 0.0:
                top_candidates.append(toolbar_h)
            if splitter_fr is not None and (splitter_y - win_y) > 0.0:
                top_candidates.append(round(splitter_y - win_y, 2))
            content_top_offset = round(max(top_candidates), 2) if top_candidates else 52.0
            active_chat_title = extract_active_chat_title(title)

            return {
                "ok": True,
                "trusted": True,
                "window": {
                    "x": round(win_x, 2),
                    "y": round(win_y, 2),
                    "w": round(win_w, 2),
                    "h": round(win_h, 2),
                },
                "title": title,
                "minimized": minimized,
                "is_frontmost": is_frontmost,
                "fullscreen": fullscreen,
                "sidebar_open": sidebar_open,
                "sidebar_x": sidebar_x,
                "sidebar_w": sidebar_w,
                "splitter_x": splitter_x,
                "sidebar_rect": _rect_dict(sidebar_fr) if sidebar_open else None,
                "splitter_rect": _rect_dict(splitter_fr),
                "toolbar_rect": _rect_dict(toolbar_fr),
                "toolbar_h": toolbar_h,
                "splitter_y": splitter_y,
                "content_top_offset": content_top_offset,
                "search_button_rect": _rect_dict(search_fr),
                "toggle_button_rect": _rect_dict(toggle_fr),
                "active_chat_title": active_chat_title,
            }
        finally:
            if win:
                self.cf.CFRelease(win)
            self.cf.CFRelease(ax_app)


def _get_ax_bridge() -> _MacAXBridge | None:
    global _AX_BRIDGE
    if sys.platform != "darwin":
        return None
    if _AX_BRIDGE is False:
        return None
    if _AX_BRIDGE is not None:
        return _AX_BRIDGE
    with _AX_BRIDGE_LOCK:
        if _AX_BRIDGE is False:
            return None
        if _AX_BRIDGE is None:
            try:
                _AX_BRIDGE = _MacAXBridge()
            except Exception:
                _AX_BRIDGE = False
                return None
        return _AX_BRIDGE


def _read_gemini_sidebar_layout_uncached(pid: int) -> dict[str, Any]:
    bridge = _get_ax_bridge()
    if bridge is None:
        return {"ok": False, "trusted": False}
    try:
        res = bridge.read_sidebar_layout(pid)
    except Exception:
        return {"ok": False, "trusted": False}
    if isinstance(res, dict) and res.get("ok"):
        raw_title = str(res.get("title") or "")
        active_chat_title = str(res.get("active_chat_title") or extract_active_chat_title(raw_title))
        bridge_state = _read_bridge_live_state()
        catalog_idx = get_catalog_title_index()
        active_conv_id = match_active_conv_id(
            raw_title,
            catalog_idx,
            last_active_conv_id=bridge_state["last_active_conv_id"],
            last_active_ts=bridge_state["last_active_ts"],
            busy_conv_ids=bridge_state["busy_conv_ids"],
        )
        res["active_chat_title"] = active_chat_title
        res["active_conv_id"] = active_conv_id
        _record_last_ax_title(pid, raw_title, active_chat_title)
    return res


def _read_gemini_sidebar_layout(pid: int) -> dict[str, Any]:
    """Read Gemini.app's live window frame, title, active chat, and native sidebar layout with single-flight coalescing and stale-while-timeout fallback."""
    if sys.platform != "darwin" or not isinstance(pid, int) or pid <= 0 or pid > 2_147_483_647:
        return {"ok": False, "trusted": False}

    now = time.monotonic()
    wait_evt: threading.Event | None = None
    my_evt: threading.Event | None = None
    with _LAYOUT_CACHE_LOCK:
        cached = _LAYOUT_CACHE.get(pid)
        if cached is not None and (now - cached[0]) < _LAYOUT_COALESCE_TTL:
            return dict(cached[1])
        wait_evt = _LAYOUT_INFLIGHT.get(pid)
        if wait_evt is None:
            my_evt = threading.Event()
            _LAYOUT_INFLIGHT[pid] = my_evt

    if wait_evt is not None:
        wait_evt.wait(timeout=_LAYOUT_WAIT_TIMEOUT)
        check_now = time.monotonic()
        with _LAYOUT_CACHE_LOCK:
            cached = _LAYOUT_CACHE.get(pid)
            if cached is not None and (check_now - cached[0]) < _LAYOUT_STALE_TTL:
                out = dict(cached[1])
                if (check_now - cached[0]) >= _LAYOUT_COALESCE_TTL:
                    out["stale"] = True
                return out
        return {"ok": False, "trusted": True, "error": "ax_timeout", "stale": False}

    result: dict[str, Any] = {"ok": False, "trusted": False}
    try:
        result = _read_gemini_sidebar_layout_uncached(pid)
        if not result.get("ok"):
            check_now = time.monotonic()
            with _LAYOUT_CACHE_LOCK:
                prev = _LAYOUT_CACHE.get(pid)
                if prev is not None and prev[1].get("ok") and (check_now - prev[0]) < _LAYOUT_STALE_TTL:
                    stale_out = dict(prev[1])
                    stale_out["stale"] = True
                    return stale_out
        return dict(result)
    finally:
        fin_now = time.monotonic()
        with _LAYOUT_CACHE_LOCK:
            if len(_LAYOUT_CACHE) > 16:
                _LAYOUT_CACHE.clear()
            prev = _LAYOUT_CACHE.get(pid)
            if result.get("ok") or prev is None or not prev[1].get("ok") or (fin_now - prev[0]) >= _LAYOUT_STALE_TTL:
                _LAYOUT_CACHE[pid] = (fin_now, dict(result))
            _LAYOUT_INFLIGHT.pop(pid, None)
        if my_evt is not None:
            my_evt.set()


def _overlay_token_path() -> Path:
    env_p = os.environ.get("FAST_HOST_OVERLAY_TOKEN_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "fast-host-mcp" / "overlay_token"
    env_rt = os.environ.get("FAST_HOST_RUNTIME_DIR", "").strip()
    if env_rt:
        return Path(env_rt).expanduser() / "overlay_token"
    from core.runtime import RUNTIME_ROOT

    return RUNTIME_ROOT / "overlay_token"


def get_overlay_token() -> str:
    """Load or atomically create (mode 0o600) the localhost overlay auth token."""
    tok_path = _overlay_token_path()
    with _OVERLAY_TOKEN_LOCK:
        try:
            if tok_path.is_file():
                existing = tok_path.read_text(encoding="utf-8", errors="replace").strip()
                if existing:
                    return existing
        except OSError:
            pass

        tok_path.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(32)
        tmp_path = tok_path.parent / f".overlay_token.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (token + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            if os.name != "nt":
                os.chmod(tmp_path, 0o600)
            try:
                os.link(tmp_path, tok_path)
                os.unlink(tmp_path)
                return token
            except FileExistsError:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                existing = tok_path.read_text(encoding="utf-8", errors="replace").strip()
                if existing:
                    return existing
                fd2 = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.write(fd2, (token + "\n").encode("utf-8"))
                    os.fsync(fd2)
                finally:
                    os.close(fd2)
                if os.name != "nt":
                    os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, tok_path)
                return token
            except OSError:
                os.replace(tmp_path, tok_path)
                return token
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise


def _check_overlay_auth(request: Request) -> Response | None:
    if not _is_strict_local_dashboard_req(request):
        return JSONResponse({"ok": False, "error": "forbidden_non_local"}, status_code=403)
    token = get_overlay_token()
    provided = request.headers.get("x-overlay-token", "")
    if not token or not secrets.compare_digest(provided, token):
        return JSONResponse({"ok": False, "error": "invalid_overlay_token"}, status_code=403)
    return None


def _overlay_call_project_tool(args: dict[str, Any], fallback_fn: Any = None) -> dict[str, Any]:
    res = _call_upstream_dashboard_tool("project", args, channel="overlay")
    if isinstance(res, dict) and res.get("restarting") and callable(fallback_fn):
        return fallback_fn()
    return res


def _build_overlay_state_sync(
    conv_id: str,
    include_archived: bool,
    project_param: str = "",
    *,
    compact: bool = False,
    window_title: str = "",
) -> dict[str, Any]:
    bridge_state = _read_bridge_live_state()
    eff_window_title = window_title if window_title else _get_recent_ax_window_title(max_age=30.0)
    snap = get_overlay_tree_snapshot(
        conv_id=conv_id,
        include_archived=include_archived,
        project_param=project_param,
        window_title=eff_window_title,
        last_active_conv_id=bridge_state["last_active_conv_id"],
        last_active_ts=bridge_state["last_active_ts"],
        busy_conv_ids=bridge_state["busy_conv_ids"],
        include_legacy_lists=not compact,
    )
    snap["bridge_online"] = bridge_state["bridge_online"]
    return snap


async def overlay_api_state(request: Request) -> Response:
    auth_err = _check_overlay_auth(request)
    if auth_err is not None:
        return auth_err
    conv_id = request.query_params.get("conv_id", "").strip()
    project_param = request.query_params.get("project", "").strip()
    include_archived = request.query_params.get("include_archived", "").strip().lower() in ("1", "true", "yes")
    compact = request.query_params.get("compact", "").strip().lower() in ("1", "true", "yes")
    window_title = (
        request.query_params.get("window_title")
        or request.query_params.get("title")
        or ""
    ).strip()
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(
        _PROXY_POOL,
        lambda: _build_overlay_state_sync(
            conv_id,
            include_archived,
            project_param,
            compact=compact,
            window_title=window_title,
        ),
    )
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


async def overlay_api_gemini_layout(request: Request) -> Response:
    auth_err = _check_overlay_auth(request)
    if auth_err is not None:
        return auth_err
    raw_pid = request.query_params.get("pid", "").strip()
    try:
        pid = int(raw_pid)
    except ValueError:
        pid = 0
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(_LAYOUT_POOL, _read_gemini_sidebar_layout, pid)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _resolve_overlay_pin_target(body: dict[str, Any]) -> str:
    raw_target = str(body.get("target", "")).strip().lower()
    if (
        bool(body.get("unpin"))
        or (body.get("pinned") is False)
        or raw_target in ("unpin", "false", "0", "off", "no")
    ):
        return "unpin"
    if (
        (body.get("pinned") is True)
        or (body.get("unpin") is False)
        or raw_target in ("pin", "true", "1", "on", "yes")
    ):
        return "pin"
    return ""


async def overlay_api_action(request: Request) -> Response:
    auth_err = _check_overlay_auth(request)
    if auth_err is not None:
        return auth_err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)

    op = str(body.get("op", "")).strip()
    loop = asyncio.get_running_loop()
    hdrs = {"Cache-Control": "no-store"}

    if op == "select_sidebar_project":
        raw_slug = body.get("slug")
        slug = "" if raw_slug is None else str(raw_slug).strip()
        raw_sync = body.get("sync_active")
        sync_active = True if raw_sync is None else bool(raw_sync)

        def _do_select_sidebar() -> dict[str, Any]:
            res_sel = set_sidebar_selected_project(slug or None, sync_active=False)
            if res_sel.get("ok") and slug and sync_active:
                target_slug = str(res_sel["slug"])
                sel = _overlay_call_project_tool(
                    {"action": "select", "slug": target_slug},
                    lambda: set_active_project(target_slug, source="overlay"),
                )
                res_sel["sync_active"] = True
                res_sel["active_project"] = (
                    sel.get("active_project", target_slug) if isinstance(sel, dict) else target_slug
                )
            return res_sel

        res = await loop.run_in_executor(_PROXY_POOL, _do_select_sidebar)
        return JSONResponse(res, headers=hdrs)

    if op == "prepare_standalone_chat":
        res = await loop.run_in_executor(_PROXY_POOL, clear_pending_new_chat)
        return JSONResponse(res, headers=hdrs)

    if op == "prepare_new_chat":
        slug = str(body.get("slug") or "").strip()
        if not slug:
            res = await loop.run_in_executor(_PROXY_POOL, clear_pending_new_chat)
            return JSONResponse(res, headers=hdrs)

        res = await loop.run_in_executor(_PROXY_POOL, prepare_new_chat_project, slug)
        return JSONResponse(res, headers=hdrs)

    if op == "bind_conv":
        conv_id = str(body.get("conv_id") or "").strip()
        if not conv_id:
            return JSONResponse({"ok": False, "code": "invalid_conv_id", "error": "conv_id is required"}, status_code=400)
        slug = str(body.get("slug") or "").strip()
        title = str(body.get("title") or "").strip()
        sync_active = bool(body.get("sync_active", False))
        sync_sidebar = bool(body.get("sync_sidebar", False))
        if not slug:
            res = await loop.run_in_executor(_PROXY_POOL, unbind_conversation_project, conv_id)
            return JSONResponse(res, headers=hdrs)

        def _do_bind() -> dict[str, Any]:
            res_bind = bind_conversation_project(
                conv_id,
                slug,
                title=title,
                sync_active=False,
                sync_sidebar=sync_sidebar,
            )
            if res_bind.get("ok") and sync_active:
                target_slug = str(res_bind["slug"])
                sel = _overlay_call_project_tool(
                    {"action": "select", "slug": target_slug},
                    lambda: set_active_project(target_slug, source="overlay"),
                )
                res_bind["sync_active"] = True
                res_bind["active_project"] = (
                    sel.get("active_project", target_slug) if isinstance(sel, dict) else target_slug
                )
            return res_bind

        res = await loop.run_in_executor(_PROXY_POOL, _do_bind)
        return JSONResponse(res, headers=hdrs)

    if op == "rename_conv":
        conv_id = str(body.get("conv_id") or "").strip()
        if not conv_id:
            return JSONResponse({"ok": False, "code": "invalid_conv_id", "error": "conv_id is required"}, status_code=400)
        title = str(body.get("title") or "").strip()
        if not title:
            return JSONResponse({"ok": False, "code": "invalid_title", "error": "title is required"}, status_code=400)
        res = await loop.run_in_executor(_PROXY_POOL, rename_conversation_title, conv_id, title)
        return JSONResponse(res, headers=hdrs)

    if op == "sync_catalog":
        items = body.get("items")
        if not isinstance(items, list):
            return JSONResponse({"ok": False, "code": "invalid_items", "error": "items list is required"}, status_code=400)
        title_source = str(body.get("title_source") or "catalog").strip() or "catalog"
        mode = str(body.get("mode") or "").strip().lower()
        backfill_only = mode == "ax_backfill"
        count = await loop.run_in_executor(
            _PROXY_POOL,
            lambda: upsert_conv_catalog(items, title_source=title_source, backfill_only=backfill_only),
        )
        return JSONResponse({"ok": True, "upserted": count, "count": count, "mode": mode or "default"}, headers=hdrs)

    if op == "select_active":
        slug = str(body.get("slug", "")).strip()
        if not slug:
            args: dict[str, Any] = {"action": "select", "slug": "", "target": "clear"}
            fb = lambda: clear_active_project(source="overlay")
        else:
            args = {"action": "select", "slug": slug}
            fb = lambda: set_active_project(slug, source="overlay")
        res = await loop.run_in_executor(_PROXY_POOL, _overlay_call_project_tool, args, fb)
        return JSONResponse(res, headers=hdrs)

    if op == "link":
        path_val = str(body.get("path", "")).strip()
        if not path_val:
            return JSONResponse(
                {"ok": False, "code": "invalid_project_path", "error": "path is required"}, status_code=400
            )
        slug = str(body.get("slug", "")).strip()
        bind_cid = str(body.get("bind_conv_id", "")).strip()
        sync_active = bool(body.get("sync_active", False))

        def _do_link() -> dict[str, Any]:
            res_link = _overlay_call_project_tool(
                {"action": "link", "path": path_val, "slug": slug},
                lambda: link_project(path_val, slug=slug),
            )
            if isinstance(res_link, dict) and res_link.get("ok") and bind_cid and res_link.get("slug"):
                linked_slug = str(res_link["slug"])
                bind_res = bind_conversation_project(bind_cid, linked_slug, sync_active=False)
                res_link = {**res_link, "bound_conv_id": bind_cid, "binding": bind_res}
                if sync_active:
                    _overlay_call_project_tool(
                        {"action": "select", "slug": linked_slug},
                        lambda: set_active_project(linked_slug, source="overlay"),
                    )
            return res_link

        res = await loop.run_in_executor(_PROXY_POOL, _do_link)
        return JSONResponse(res, headers=hdrs)

    if op == "create":
        slug = str(body.get("slug", "")).strip()
        if not slug:
            return JSONResponse({"ok": False, "code": "invalid_slug", "error": "slug is required"}, status_code=400)
        desc = str(body.get("description", ""))
        bind_cid = str(body.get("bind_conv_id", "")).strip()
        sync_active = bool(body.get("sync_active", False))

        def _do_create() -> dict[str, Any]:
            res_create = _overlay_call_project_tool(
                {"action": "create", "slug": slug, "content": desc},
                lambda: create_project(slug, description=desc),
            )
            if isinstance(res_create, dict) and res_create.get("ok") and bind_cid and res_create.get("slug"):
                created_slug = str(res_create["slug"])
                bind_res = bind_conversation_project(bind_cid, created_slug, sync_active=False)
                res_create = {**res_create, "bound_conv_id": bind_cid, "binding": bind_res}
                if sync_active:
                    _overlay_call_project_tool(
                        {"action": "select", "slug": created_slug},
                        lambda: set_active_project(created_slug, source="overlay"),
                    )
            return res_create

        res = await loop.run_in_executor(_PROXY_POOL, _do_create)
        return JSONResponse(res, headers=hdrs)

    if op == "scan":
        path_val = str(body.get("path", "")).strip()
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _overlay_call_project_tool,
            {"action": "scan", "path": path_val},
            lambda: scan_projects(extra_root=path_val or None),
        )
        return JSONResponse(res, headers=hdrs)

    if op == "pin":
        slug = str(body.get("slug", "")).strip()
        if not slug:
            return JSONResponse({"ok": False, "code": "invalid_slug", "error": "slug is required"}, status_code=400)
        pin_target = _resolve_overlay_pin_target(body)

        def _fb_pin() -> dict[str, Any]:
            rec = get_project(slug)
            if rec is None:
                return {"ok": False, "code": "project_not_found", "error": f"Registered project not found: {slug}"}
            want = False if pin_target == "unpin" else (True if pin_target == "pin" else not bool(rec.get("pinned")))
            return pin_project(str(rec["slug"]), pinned=want)

        res = await loop.run_in_executor(
            _PROXY_POOL,
            _overlay_call_project_tool,
            {"action": "pin", "slug": slug, "target": pin_target},
            _fb_pin,
        )
        return JSONResponse(res, headers=hdrs)

    if op == "archive":
        slug = str(body.get("slug", "")).strip()
        if not slug:
            return JSONResponse({"ok": False, "code": "invalid_slug", "error": "slug is required"}, status_code=400)
        unarchive = (
            bool(body.get("unarchive"))
            or (body.get("archived") is False)
            or str(body.get("target", "")).strip().lower() in ("unarchive", "restore", "false", "0")
        )
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _overlay_call_project_tool,
            {"action": "archive", "slug": slug, "target": "unarchive" if unarchive else ""},
            lambda: archive_project(slug, archived=not unarchive),
        )
        return JSONResponse(res, headers=hdrs)

    if op == "delete":
        slug = str(body.get("slug", "")).strip()
        if not slug:
            return JSONResponse({"ok": False, "code": "invalid_slug", "error": "slug is required"}, status_code=400)

        def _do_delete() -> dict[str, Any]:
            res_del = delete_project(slug)
            if res_del.get("ok") and res_del.get("active_changed"):
                new_act = str(res_del.get("active_project") or "").strip()
                if new_act:
                    _overlay_call_project_tool({"action": "select", "slug": new_act}, lambda: {"ok": True})
                else:
                    _overlay_call_project_tool(
                        {"action": "select", "slug": "", "target": "clear"}, lambda: {"ok": True}
                    )
            return res_del

        res = await loop.run_in_executor(_PROXY_POOL, _do_delete)
        return JSONResponse(res, headers=hdrs)

    if op == "prune_empty":

        def _do_prune() -> dict[str, Any]:
            res_pr = prune_empty_projects()
            if res_pr.get("ok") and res_pr.get("active_changed"):
                new_act = str(res_pr.get("active_project") or "").strip()
                if new_act:
                    _overlay_call_project_tool({"action": "select", "slug": new_act}, lambda: {"ok": True})
                else:
                    _overlay_call_project_tool(
                        {"action": "select", "slug": "", "target": "clear"}, lambda: {"ok": True}
                    )
            return res_pr

        res = await loop.run_in_executor(_PROXY_POOL, _do_prune)
        return JSONResponse(res, headers=hdrs)

    if op == "todo_add":
        slug = str(body.get("slug", "")).strip()
        content = str(body.get("content", "")).strip()
        if not content:
            return JSONResponse({"ok": False, "code": "invalid_content", "error": "content is required"}, status_code=400)

        def _do_todo_add() -> dict[str, Any]:
            eff_slug = slug or get_sidebar_selected_project() or get_active_project_slug() or ""
            return _overlay_call_project_tool(
                {"action": "todo", "slug": eff_slug, "query": "add", "content": content},
                lambda: todo_op(eff_slug, "add", content=content),
            )

        res = await loop.run_in_executor(_PROXY_POOL, _do_todo_add)
        return JSONResponse(res, headers=hdrs)

    if op in ("todo_done", "todo_remove"):
        slug = str(body.get("slug", "")).strip()
        raw_target = body.get("target")
        target = "" if raw_target is None else str(raw_target).strip()
        if not target:
            return JSONResponse({"ok": False, "code": "invalid_target", "error": "target is required"}, status_code=400)
        sub = "done" if op == "todo_done" else "remove"

        def _do_todo_mut() -> dict[str, Any]:
            eff_slug = slug or get_sidebar_selected_project() or get_active_project_slug() or ""
            return _overlay_call_project_tool(
                {"action": "todo", "slug": eff_slug, "query": sub, "target": target},
                lambda: todo_op(eff_slug, sub, target=target),
            )

        res = await loop.run_in_executor(_PROXY_POOL, _do_todo_mut)
        return JSONResponse(res, headers=hdrs)

    if op == "verify":
        slug = str(body.get("slug", "")).strip()
        kind = str(body.get("kind") or body.get("query") or "auto").strip() or "auto"
        res = await loop.run_in_executor(
            _PROXY_POOL,
            _call_upstream_dashboard_tool,
            "project",
            {"action": "verify", "slug": slug, "query": kind},
        )
        return JSONResponse(res, headers=hdrs)

    return JSONResponse({"ok": False, "error": f"Unknown op: {op}"}, status_code=400)


try:
    get_overlay_token()
except OSError:
    pass
