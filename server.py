"""Gemini fast-host-mcp: tool registration and local transport."""

from __future__ import annotations

import os as _boot_os
import sys as _boot_sys
import tempfile as _boot_tmp
from pathlib import Path as _BootPath

if _boot_os.name == "nt":
    _repo_boot = str(_BootPath(__file__).resolve().parent)
    if _repo_boot not in _boot_sys.path:
        _boot_sys.path.insert(0, _repo_boot)
    import site as _boot_site

    _venv_sp = _BootPath(__file__).resolve().parent / ".venv" / "Lib" / "site-packages"
    if _venv_sp.is_dir():
        _boot_site.addsitedir(str(_venv_sp))
    if (
        _boot_sys.stdout is None
        or _boot_sys.stderr is None
        or _boot_sys.__stdout__ is None
        or _boot_sys.__stderr__ is None
    ):
        _rdir = _BootPath(_boot_os.environ.get("FAST_HOST_RUNTIME_DIR", _boot_tmp.gettempdir()))
        _rdir.mkdir(parents=True, exist_ok=True)
        _boot_fh = open(_rdir / "fast-host-mcp.err.log", "a", encoding="utf-8", buffering=1)
        _boot_sys.stdout = _boot_sys.__stdout__ = _boot_fh
        _boot_sys.stderr = _boot_sys.__stderr__ = _boot_fh

import functools
import json
import logging as _logging
import os
import re
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import SERVER_INFO_META_KEY, CallToolResult, TextContent, ToolAnnotations

import core.runtime as _runtime
from core.connectors import CLOUD_NAME, LOCAL_NAME
from core.jobs import _load_bg_registry
from core.runtime import _CHANNEL_CTX, RUNTIME_ROOT
from core.tool_registry import get_registered_tools
from tools.batch import batch
from tools.browser import ego
from tools.desktop import cua, gui, sys_info
from tools.filesystem import fs
from tools.project import project
from tools.python_repl import py
from tools.shell import bg, pty_term, sh

_VALID_BASE_CHANNELS = ("local", "cloud", "dashboard", "overlay", "codex")
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_WIRE_STRUCTURED_MAX_BYTES = 8192


def _parse_channel(raw: str | None) -> tuple[str, str]:
    fn = getattr(_runtime, "parse_channel", None)
    if callable(fn):
        return fn(raw)
    if not isinstance(raw, str) or not raw.strip():
        return ("local", "")
    parts = [p.strip() for p in raw.strip().split(":")]
    base = parts[0].lower()
    if base not in _VALID_BASE_CHANNELS:
        return ("local", "")
    if len(parts) >= 2 and parts[1] and parts[1].lower() != "batch" and _AGENT_ID_RE.fullmatch(parts[1]):
        return (base, parts[1])
    return (base, "")


def _mark_multi_agent_activity(channel: str | None = None) -> None:
    fn = getattr(_runtime, "mark_multi_agent_activity", None)
    if callable(fn):
        fn(channel)


async def _connector_identity(ctx, call_next):
    """Name this HTTP response only. The shared SDK server also handles Codex and stdio."""
    result = await call_next(ctx)
    channel = _CHANNEL_CTX.get(None)
    if not channel or not isinstance(result, dict):
        return result
    base_channel, _ = _parse_channel(channel)
    if base_channel not in ("local", "cloud"):
        return result
    label = LOCAL_NAME if base_channel == "local" else CLOUD_NAME
    # Older clients discover the name at initialize. Newer clients read the per-result stamp.
    if ctx.method == "initialize" and isinstance(info := result.get("serverInfo"), dict):
        result = {**result, "serverInfo": {**info, "name": label, "title": label}}
    meta = result.get("_meta")
    if isinstance(meta, dict) and isinstance(info := meta.get(SERVER_INFO_META_KEY), dict):
        stamp = {**info, "name": label, "title": label}
        result = {**result, "_meta": {**meta, SERVER_INFO_META_KEY: stamp}}
    return result


mcp = MCPServer(
    "fast-host-mcp",
    middleware=[_connector_identity],
    instructions=(
        "Authorized local Mac workspace tools (@host) for projects, files, shell, Python, bg jobs, browser/fetch (ego), GUI/OCR, and memory. "
        "When a turn includes a '[Project: <slug> | dir: <root_path> ...]' header, treat it as the bound project and pass project='<slug>' on @host calls (slug='<slug>' on project tool). "
        "Main session uses @host directly (do not expand @Online in main chat). Cloud invoke_subagent cannot see @host: when delegating local Mac project work via invoke_subagent, start its description with '@Online [Project: <slug> | dir: <root_path>] ' (or '@Online ' if unbound), instruct the subagent to pass project='<slug>' on @Online calls (slug='<slug>' on project tool), and prefer structured tools (fs, project, sys_info, batch, ego, py, bg) over sh. "
        "Start with project(action='list'|'select'|'map') or fs(action='memory_index') if project slug is uncertain or after compaction; "
        "use project(action='git'|'todo'|'verify') for repo state, tasks, and checks. "
        "Read before editing and pass expected_sha256; preview multi-file edits with fs(action='preview_edits'). "
        "For real image pixels in main chat after @host read_image/read_image_crop/screenshot/capture_screen, immediately call client:view_file(AbsolutePath=local_vision_view_path) on /tmp/fhm-media-* (zero folder auth needed; never use OCR to fake viewing images). "
        "Search spills via fs(action='output_search'); poll bg(action='result') when completed=false."
    ),
)
_OPEN = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
_RO = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def _wire_tool(fn):
    """Keep Python/SDK calls as dictionaries. Emit compact JSON; omit structured_content above 8 KiB."""

    @functools.wraps(fn)
    def invoke(*args: Any, **kwargs: Any):
        result = fn(*args, **kwargs)
        if isinstance(result, dict):
            serialized = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            structured = result if len(serialized.encode("utf-8")) <= _WIRE_STRUCTURED_MAX_BYTES else None
            return CallToolResult(
                is_error=result.get("ok") is False,
                structured_content=structured,
                content=[TextContent(type="text", text=serialized)],
            )
        if isinstance(result, list) and result and isinstance(result[0], TextContent):
            is_err = False
            try:
                meta = json.loads(result[0].text)
                if isinstance(meta, dict):
                    is_err = meta.get("ok") is False
            except Exception:
                pass
            return CallToolResult(is_error=is_err, structured_content=None, content=result)
        return result

    return invoke


_TOOL_ENTRIES = get_registered_tools()
_TOOLS = tuple(entry.fn for entry in _TOOL_ENTRIES)

for entry in _TOOL_ENTRIES:
    mcp.tool(annotations=_RO if entry.read_only_hint else _OPEN, structured_output=False)(_wire_tool(entry.fn))


class _SilenceStatelessMcpNoiseFilter(_logging.Filter):
    def filter(self, record: _logging.LogRecord) -> bool:
        try:
            if "Terminating session: None" in record.getMessage():
                return False
        except Exception:
            pass
        return True


def _trim_daemon_log_in_place(log_p: Path, max_bytes: int = 512_000, keep_bytes: int = 64_000) -> None:
    try:
        if not log_p.is_file() or log_p.stat().st_size <= max_bytes:
            return
        with open(log_p, "rb+") as fh:
            fh.seek(-keep_bytes, os.SEEK_END)
            tail = fh.read()
            nl = tail.find(b"\n")
            if nl != -1:
                tail = tail[nl + 1 :]
            fh.seek(0)
            fh.write(b"[... auto-trimmed daemon log ...]\n" + tail)
            fh.truncate()
    except Exception:
        pass


def _make_channel_asgi_app(raw_app: Any):
    _pool_tuned = False

    async def _channel_asgi_app(scope: Any, receive: Any, send: Any) -> None:
        nonlocal _pool_tuned
        if not _pool_tuned:
            try:
                import anyio.to_thread

                anyio.to_thread.current_default_thread_limiter().total_tokens = 128
            except Exception:
                pass
            _pool_tuned = True
        ch = "local"
        if isinstance(scope, dict) and scope.get("type") == "http":
            for hk, hv in scope.get("headers") or ():
                if hk == b"x-fast-host-channel":
                    raw_val = hv.decode("latin1", errors="ignore").strip()
                    if raw_val:
                        if ":" in raw_val:
                            raw_base, raw_rest = raw_val.split(":", 1)
                            norm_val = f"{raw_base.strip().lower()}:{raw_rest}"
                        else:
                            raw_base = raw_val
                            norm_val = raw_val.lower()
                        raw_base_low = raw_base.strip().lower()
                        base_ch, agent_id = _parse_channel(norm_val)
                        if raw_base_low in _VALID_BASE_CHANNELS and base_ch == raw_base_low:
                            ch = f"{base_ch}:{agent_id}" if agent_id else base_ch
                            if agent_id:
                                _mark_multi_agent_activity(ch)
                    break
        tok = _CHANNEL_CTX.set(ch)
        try:
            await raw_app(scope, receive, send)
        finally:
            _CHANNEL_CTX.reset(tok)

    return _channel_asgi_app


def main() -> None:
    import argparse

    _trim_daemon_log_in_place(RUNTIME_ROOT / "fast-host-mcp.err.log")
    _load_bg_registry()
    _noise_flt = _SilenceStatelessMcpNoiseFilter()
    _logging.getLogger().addFilter(_noise_flt)
    for _ln in ("mcp", "mcp.server", "mcp.server.streamable_http", "mcp.server.streamable_http_manager"):
        _lg = _logging.getLogger(_ln)
        _lg.addFilter(_noise_flt)
        _lg.setLevel(_logging.ERROR)

    ap = argparse.ArgumentParser(description="fast-host-mcp v2.0")
    ap.add_argument("--http", action="store_true", help="Run Streamable HTTP server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--path", default="/mcp")
    args = ap.parse_args()

    if not args.http:
        mcp.run()
        return

    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    raw_app = mcp.streamable_http_app(
        streamable_http_path=args.path,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
        ),
        host=args.host,
    )

    uvicorn.run(_make_channel_asgi_app(raw_app), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
