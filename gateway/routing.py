"""Choose a transport for Fast Host only. Device hints are routing hints, never authentication."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import Counter
from typing import Any

from starlette.datastructures import Headers

from core.connectors import CLOUD_NAME, LOCAL_NAME

REMOTE_PREFIX = (
    f"[{CLOUD_NAME} · Fast Host on Windows] Authorized host execution on Windows "
    "(WSL2/PowerShell, Python, GPU, filesystem, batch & background jobs). "
    if os.name == "nt"
    else (
        f"[{CLOUD_NAME} · Fast Host remote/subagent] Authorized user-owned macOS workspace tools. "
        f"Main Mac sessions with @{LOCAL_NAME} mounted should use @{LOCAL_NAME}; "
        f"cloud subagents (invoke_subagent), mobile/web, and scheduled tasks use @{CLOUD_NAME} directly "
        f"(prefer fs, project, sys_info, batch, ego, py, bg over sh; pass caller_device='macos_unmounted' only if prompted). "
    )
)
DEVICE_SCHEMA = {
    "type": "string",
    "enum": ["macos", "macos_unmounted", "mobile", "other", "unknown"],
    "description": (
        "Routing hint for the calling session. Pass 'macos' ONLY if local @host (custom_local_mcp__*) tools "
        "are currently mounted and available in this session. If local @host is NOT mounted (unmounted Mac session, "
        "scheduled cloud task, or web fallback), pass 'macos_unmounted' or 'other'. Use 'mobile' for phone/tablet."
    ),
}

_LOCK = threading.Lock()
_STARTED = int(time.time())
_COUNTS: Counter[str] = Counter()


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return {
            "since": _STARTED,
            "mac_blocked": _COUNTS["mac_blocked"],
            "mobile": _COUNTS["mobile"],
            "other": _COUNTS["other"],
            "unknown": _COUNTS["unknown"],
        }


def _device(headers: Headers, declared: Any) -> str:
    """Do not infer the device from the tunnel address, account, or a concurrent local session."""
    if declared in ("macos_unmounted", "other"):
        return "other"
    if declared == "mobile":
        return "mobile"
    if declared == "macos":
        return "macos"
    platform = headers.get("sec-ch-ua-platform", "").strip(' "').casefold()
    ua = headers.get("user-agent", "").casefold()
    # iOS can include "like Mac OS X", and iPad desktop mode may look like macOS.
    if platform in ("android", "ios", "ipados") or re.search(r"\b(?:iphone|ipad|ipod|android|mobile)\b", ua):
        return "mobile"
    if platform in ("macos", "mac os x") or re.search(r"\b(?:geminimacos|gemini-macos)\b", ua):
        return "macos"
    return "unknown"


def route_request(body: bytes, headers: Headers) -> tuple[bytes, dict[str, Any] | None]:
    """Called only after OAuth. Never empty tools/list; allow unmounted fallback without deadlock."""
    try:
        rpc = json.loads(body)
    except (ValueError, RecursionError):
        return body, None
    if not isinstance(rpc, dict):
        return body, None
    method = rpc.get("method")
    if method != "tools/call":
        return body, None
    params = rpc.get("params")
    args = params.get("arguments") if isinstance(params, dict) else None
    supplied = isinstance(args, dict) and "caller_device" in args
    device = _device(headers, args.pop("caller_device") if supplied else None)
    with _LOCK:
        _COUNTS["mac_blocked" if device == "macos" else device] += 1
    if device == "macos" and os.name != "nt":
        message = (
            f"This request was not executed. If @{LOCAL_NAME} (custom_local_mcp__*) is mounted in this session, "
            f"select @{LOCAL_NAME} on the Mac (127.0.0.1:8788) and use its full registered tool name. "
            f"If @{LOCAL_NAME} is NOT mounted in this session, retry @{CLOUD_NAME} with caller_device='macos_unmounted'."
        )
        response: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": rpc.get("id"),
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": message}],
                "structuredContent": {"ok": False, "code": "local_mcp_required", "executed": 0, "error": message},
            },
        }
        return body, response
    # Preserve the existing local tool contracts, including strict batch validation.
    return (json.dumps(rpc, separators=(",", ":")).encode() if supplied else body), None
