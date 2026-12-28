"""Choose a transport for Fast Host only. Device hints are routing hints, never authentication."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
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
AGENT_ID_SCHEMA = {
    "type": "string",
    "description": "Optional caller ID ([A-Za-z0-9._-]{1,48}) for multi-agent session and file isolation.",
}
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")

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


def validate_agent_id(raw: Any) -> str:
    """Validate an explicit agent_id matching [A-Za-z0-9._-]{1,48}."""
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    return val if _AGENT_ID_RE.fullmatch(val) else ""


def _sanitize_session_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip()).strip(".-_")[:48]
    return cleaned if cleaned and _AGENT_ID_RE.fullmatch(cleaned) else ""


def resolve_agent_id(declared: Any, headers: Headers, *, generate_fallback: bool = True) -> str:
    """Resolve agent_id from explicit arg -> sanitized Mcp-Session-Id header -> per-request req-<uuid8>."""
    valid = validate_agent_id(declared)
    if valid:
        return valid
    sess = _sanitize_session_id(headers.get("mcp-session-id", ""))
    if sess:
        return sess
    if generate_fallback:
        return f"req-{uuid.uuid4().hex[:8]}"
    return ""


def route_request_with_channel(body: bytes, headers: Headers) -> tuple[bytes, dict[str, Any] | None, str]:
    """Called only after OAuth. Strip routing/identity hints and resolve X-Fast-Host-Channel."""
    try:
        rpc = json.loads(body)
    except (ValueError, RecursionError):
        sess = resolve_agent_id(None, headers, generate_fallback=False)
        return body, None, (f"cloud:{sess}" if sess else "cloud")
    if not isinstance(rpc, dict):
        sess = resolve_agent_id(None, headers, generate_fallback=False)
        return body, None, (f"cloud:{sess}" if sess else "cloud")
    method = rpc.get("method")
    if method != "tools/call":
        sess = resolve_agent_id(None, headers, generate_fallback=False)
        return body, None, (f"cloud:{sess}" if sess else "cloud")
    params = rpc.get("params")
    args = params.get("arguments") if isinstance(params, dict) else None
    modified = False
    raw_device: Any = None
    raw_agent_id: Any = None
    if isinstance(args, dict):
        if "caller_device" in args:
            raw_device = args.pop("caller_device")
            modified = True
        if "agent_id" in args:
            raw_agent_id = args.pop("agent_id")
            modified = True
        if isinstance(params, dict) and params.get("name") == "batch" and isinstance(args.get("calls"), list):
            for item in args["calls"]:
                if not isinstance(item, dict):
                    continue
                sub_args = item.get("args")
                if not isinstance(sub_args, dict):
                    continue
                if "agent_id" in sub_args:
                    sub_aid = sub_args.pop("agent_id")
                    modified = True
                    if raw_agent_id is None:
                        raw_agent_id = sub_aid
                if "caller_device" in sub_args:
                    sub_args.pop("caller_device")
                    modified = True
    agent_id = resolve_agent_id(raw_agent_id, headers, generate_fallback=True)
    channel_header = f"cloud:{agent_id}"
    device = _device(headers, raw_device)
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
        return body, response, channel_header
    # Preserve the existing local tool contracts, including strict batch validation.
    return (json.dumps(rpc, separators=(",", ":")).encode() if modified else body), None, channel_header


def route_request(body: bytes, headers: Headers) -> tuple[bytes, dict[str, Any] | None]:
    """Backward-compatible wrapper returning (forwarded_body, optional_blocked_reply)."""
    forwarded, reply, _ = route_request_with_channel(body, headers)
    return forwarded, reply
