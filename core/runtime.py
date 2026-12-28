"""Process-wide identity, paths, request context and shared job registries."""

from __future__ import annotations

import contextvars
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

MAX_OUT = 10_000
SPILL_HEAD_CHARS = 3_000
SPILL_TAIL_CHARS = 2_000
MAX_COMBINED_OUT = 12_000
BG_MAX_FINISHED = 20


_DEFAULT_RUNTIME_ROOT = Path(tempfile.gettempdir() if os.name == "nt" else "/tmp")
RUNTIME_ROOT = Path(os.environ.get("FAST_HOST_RUNTIME_DIR", str(_DEFAULT_RUNTIME_ROOT)))
BG_LOG_DIR = RUNTIME_ROOT / "fast-host-mcp-logs"
BG_LOG_DIR.mkdir(parents=True, exist_ok=True)
_BG: dict[str, dict[str, Any]] = {}
_PTY: dict[str, dict[str, Any]] = {}
_PY_NS: dict[str, Any] = {"__name__": "__fast_host_repl__"}
_PY_SPACES: dict[str, dict[str, Any]] = {"__global__": _PY_NS}
_PY_LOCK = threading.Lock()
_PY_SPACE_LOCKS: dict[str, threading.Lock] = {}
_PY_ACTIVE_JOBS: dict[str, str] = {}
WORKSPACES_ROOT = Path.home() / "Workspaces"
CLOUD_FG_DEADLINE_SEC = 18.0


def _resolve_cua_bin() -> str:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        native_rs = Path(local_app) / "Programs/trycua/cua-driver-rs/bin/cua-driver.exe"
        if native_rs.is_file():
            return str(native_rs)
        found = shutil.which("cua-driver")
        if found:
            return found
        return str(Path.home() / ".local/bin/cua-driver.exe")
    return shutil.which("cua-driver") or str(Path.home() / ".local/bin/cua-driver")


def _resolve_ego_bin() -> str:
    if os.name == "nt":
        found = shutil.which("ego-browser")
        if found and Path(found).is_file():
            return found
        roots = [
            os.environ.get("ProgramW6432") or r"C:\Program Files",
            os.environ.get("ProgramFiles") or r"C:\Program Files",
            os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local"),
        ]
        for root in roots:
            app_dir = Path(root) / "Citro Labs/ego lite/Application"
            cur = app_dir / "Current/ego-browser.exe"
            if cur.is_file():
                return str(cur)
            if app_dir.is_dir():
                cands = sorted(app_dir.glob("*/ego-browser.exe"), reverse=True)
                if cands:
                    return str(cands[0])
        return str(Path.home() / ".local/bin/ego-browser.exe")
    return shutil.which("ego-browser") or str(Path.home() / ".local/bin/ego-browser")


def _resolve_ocr_bin() -> str:
    if os.name == "nt":
        local_exe = Path.home() / ".local/bin/fast-vision-ocr.exe"
        if local_exe.is_file():
            return str(local_exe)
        return shutil.which("fast-vision-ocr") or str(local_exe)
    return shutil.which("fast-vision-ocr") or str(Path.home() / ".local/bin/fast-vision-ocr")


CUA_BIN = _resolve_cua_bin()
EGO_BIN = _resolve_ego_bin()
CUA_SOCK = Path.home() / "Library/Caches/cua-driver/cua-driver.sock"
CUA_WIN_PIPE_NAME = "cua-driver"
OCR_BIN = _resolve_ocr_bin()


def _is_test_mode() -> bool:
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("FAST_HOST_TEST_MODE", "").strip() == "1"
        or "unittest" in sys.modules
    )


def _test_audit_log_path() -> Path:
    return Path(tempfile.gettempdir()) / f"fast-host-mcp-test-{os.getpid()}" / "audit.jsonl"


_INIT_RUNTIME_DIR = os.environ.get("FAST_HOST_RUNTIME_DIR", "").strip()
_INIT_AUDIT_LOG_ENV = os.environ.get("FAST_HOST_AUDIT_LOG", "").strip()
if _INIT_AUDIT_LOG_ENV:
    AUDIT_LOG = Path(_INIT_AUDIT_LOG_ENV).expanduser()
elif _INIT_RUNTIME_DIR:
    AUDIT_LOG = RUNTIME_ROOT / "fast-host-mcp-audit.jsonl"
elif _is_test_mode():
    AUDIT_LOG = _test_audit_log_path()
else:
    AUDIT_LOG = RUNTIME_ROOT / "fast-host-mcp-audit.jsonl"
_INIT_AUDIT_LOG = AUDIT_LOG
AUDIT_MAX_BYTES = 2 * 1024 * 1024  # 2 MB per segment
AUDIT_BACKUPS = 3


def get_audit_log_path() -> Path:
    """Resolve active audit log path, isolating test runs from production /tmp audit logs."""
    if AUDIT_LOG != _INIT_AUDIT_LOG:
        return AUDIT_LOG
    explicit_audit = os.environ.get("FAST_HOST_AUDIT_LOG", "").strip()
    if explicit_audit:
        return Path(explicit_audit).expanduser()
    env_dir = os.environ.get("FAST_HOST_RUNTIME_DIR", "").strip()
    if env_dir:
        if env_dir != _INIT_RUNTIME_DIR:
            try:
                if Path(env_dir).expanduser().resolve() != _DEFAULT_RUNTIME_ROOT.resolve() or not _is_test_mode():
                    return Path(env_dir).expanduser() / "fast-host-mcp-audit.jsonl"
            except OSError:
                return Path(env_dir).expanduser() / "fast-host-mcp-audit.jsonl"
        else:
            try:
                if Path(env_dir).expanduser().resolve() != _DEFAULT_RUNTIME_ROOT.resolve():
                    return AUDIT_LOG
            except OSError:
                return AUDIT_LOG
    if _is_test_mode():
        return _test_audit_log_path()
    return AUDIT_LOG
_AUDIT_LOCK = threading.Lock()
_CHANNEL_CTX: contextvars.ContextVar[str] = contextvars.ContextVar("_CHANNEL_CTX", default="local")
_ACTIVE_CALL_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_ACTIVE_CALL_ID", default="")
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT: dict[str, dict[str, Any]] = {}
_THOUGHT_TRACE: list[dict[str, Any]] = []


_AGENT_FILE_HASHES: dict[str, str] = {}
_AGENT_FILE_MTIMES: dict[str, int] = {}
_NOTIFIED_EXT_MTIMES: dict[str, int] = {}
_CP_LOCK = threading.Lock()


_VALID_BASE_CHANNELS = ("local", "cloud", "dashboard", "overlay", "codex")
_INTERNAL_CHANNEL_SUFFIXES = frozenset({"batch", "py_host"})
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")

_MULTI_AGENT_LOCK = threading.Lock()
_LAST_MULTI_AGENT_TS: float = 0.0
_ACTIVE_AGENTS: dict[str, float] = {}
_ACTIVE_AGENTS_MAX = 256
_MULTI_AGENT_WINDOW_DEFAULT = 90.0

_FILE_PRESENCE_LOCK = threading.Lock()
_FILE_PRESENCE: dict[tuple[str, str], tuple[str, float]] = {}
_FILE_PRESENCE_MAX = 1024
_FILE_PRESENCE_TTL_DEFAULT = 60.0


def parse_channel(raw: str | None) -> tuple[str, str]:
    """Parse channel strings like 'cloud:worker-1[:batch]' into (base_channel, agent_id)."""
    if not isinstance(raw, str):
        return ("local", "")
    text = raw.strip()
    if not text:
        return ("local", "")
    parts = text.split(":")
    base = parts[0].strip()
    if base not in _VALID_BASE_CHANNELS:
        return ("local", "")
    if len(parts) < 2:
        return (base, "")
    cand = parts[1].strip()
    if not cand or cand in _INTERNAL_CHANNEL_SUFFIXES:
        return (base, "")
    if not _AGENT_ID_RE.fullmatch(cand):
        return (base, "")
    return (base, cand)


def current_caller_id() -> str:
    """Return canonical caller identity ('base:agent_id' when agent_id present, else 'base')."""
    base, agent_id = parse_channel(_CHANNEL_CTX.get())
    return f"{base}:{agent_id}" if agent_id else base


def mark_multi_agent_activity(channel: str | None = None) -> None:
    """Record multi-agent activity when channel carries a valid agent_id. Zero-cost for solo."""
    global _LAST_MULTI_AGENT_TS
    raw = _CHANNEL_CTX.get() if channel is None else channel
    base, agent_id = parse_channel(raw)
    if not agent_id:
        return
    caller = f"{base}:{agent_id}"
    now = time.monotonic()
    with _MULTI_AGENT_LOCK:
        _LAST_MULTI_AGENT_TS = now
        _ACTIVE_AGENTS[caller] = now
        if len(_ACTIVE_AGENTS) > 1:
            cutoff = now - _MULTI_AGENT_WINDOW_DEFAULT
            stale = [k for k, ts in _ACTIVE_AGENTS.items() if ts < cutoff]
            for k in stale:
                _ACTIVE_AGENTS.pop(k, None)
            if len(_ACTIVE_AGENTS) > _ACTIVE_AGENTS_MAX:
                overflow = len(_ACTIVE_AGENTS) - _ACTIVE_AGENTS_MAX
                for k, _ in sorted(_ACTIVE_AGENTS.items(), key=lambda kv: kv[1])[:overflow]:
                    _ACTIVE_AGENTS.pop(k, None)


def is_multi_agent_active(window_sec: float = 90.0) -> bool:
    """O(1) solo fast-path check; returns False immediately when no multi-agent traffic is active."""
    ts = _LAST_MULTI_AGENT_TS
    if ts <= 0.0 or window_sec <= 0.0:
        return False
    return (time.monotonic() - ts) <= window_sec


def _normalize_presence_caller(caller: str | None) -> tuple[str, bool]:
    if caller is None:
        base, agent_id = parse_channel(_CHANNEL_CTX.get())
        return (f"{base}:{agent_id}" if agent_id else base), bool(agent_id)
    text = str(caller).strip()
    if not text:
        base, agent_id = parse_channel(_CHANNEL_CTX.get())
        return (f"{base}:{agent_id}" if agent_id else base), bool(agent_id)
    if ":" in text:
        base, agent_id = parse_channel(text)
        return (f"{base}:{agent_id}" if agent_id else base), bool(agent_id)
    if text in _VALID_BASE_CHANNELS:
        return text, False
    if _AGENT_ID_RE.fullmatch(text):
        return text, True
    return "local", False


def _canon_presence_path(path: str) -> str:
    if not path:
        return ""
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return str(path)


def record_file_presence(path: str, action: str = "read", caller: str | None = None) -> None:
    """Record recent file touches for peer awareness. Zero-cost no-op in solo mode."""
    if not path:
        return
    multi = is_multi_agent_active()
    if not multi and caller is None:
        _, ctx_agent = parse_channel(_CHANNEL_CTX.get())
        if not ctx_agent:
            return
    caller_id, has_agent = _normalize_presence_caller(caller)
    if not multi and not has_agent:
        return
    if has_agent:
        if ":" in caller_id:
            mark_multi_agent_activity(caller_id)
        else:
            mark_multi_agent_activity(f"cloud:{caller_id}")
    rp = _canon_presence_path(path)
    if not rp:
        return
    act = (str(action or "read").strip() or "read")[:16]
    now = time.monotonic()
    with _FILE_PRESENCE_LOCK:
        _FILE_PRESENCE[(rp, caller_id)] = (act, now)
        if len(_FILE_PRESENCE) > _FILE_PRESENCE_MAX:
            cutoff = now - _FILE_PRESENCE_TTL_DEFAULT
            expired = [k for k, (_, ts) in _FILE_PRESENCE.items() if ts < cutoff]
            for k in expired:
                _FILE_PRESENCE.pop(k, None)
            if len(_FILE_PRESENCE) > _FILE_PRESENCE_MAX:
                overflow = len(_FILE_PRESENCE) - _FILE_PRESENCE_MAX
                for k, _ in sorted(_FILE_PRESENCE.items(), key=lambda kv: kv[1][1])[:overflow]:
                    _FILE_PRESENCE.pop(k, None)


def get_file_peers(path: str, caller: str | None = None, ttl_sec: float = 60.0) -> str:
    """Return a compact <40-char hint of peer callers who recently touched path, or '' in solo mode."""
    if not is_multi_agent_active() or not path or ttl_sec <= 0.0:
        return ""
    self_caller, _ = _normalize_presence_caller(caller)
    rp = _canon_presence_path(path)
    if not rp:
        return ""
    now = time.monotonic()
    peers: list[tuple[float, str, str]] = []
    with _FILE_PRESENCE_LOCK:
        expired: list[tuple[str, str]] = []
        for (p_key, p_caller), (act, ts) in _FILE_PRESENCE.items():
            if p_key != rp:
                continue
            age = now - ts
            if age > ttl_sec:
                if age > _FILE_PRESENCE_TTL_DEFAULT:
                    expired.append((p_key, p_caller))
                continue
            if p_caller == self_caller:
                continue
            peers.append((ts, p_caller, act))
        for k in expired:
            _FILE_PRESENCE.pop(k, None)
    if not peers:
        return ""
    peers.sort(key=lambda item: item[0], reverse=True)
    parts: list[str] = []
    total_len = 0
    for idx, (ts, p_caller, act) in enumerate(peers):
        label = p_caller.split(":", 1)[1] if ":" in p_caller else p_caller
        short_act = (act or "read")[:8]
        age_sec = max(0, int(now - ts))
        suffix = f"({short_act} {age_sec}s)"
        max_label = max(1, 39 - len(suffix))
        if len(label) > min(16, max_label):
            label = label[: min(16, max_label)]
        token = f"{label}{suffix}"
        sep_len = 2 if parts else 0
        if total_len + sep_len + len(token) < 40:
            parts.append(token)
            total_len += sep_len + len(token)
        else:
            rem = len(peers) - idx
            more = f" +{rem}"
            if parts and total_len + len(more) < 40:
                parts[-1] = parts[-1] + more
            break
    out = ", ".join(parts)
    return out[:39] if len(out) >= 40 else out
