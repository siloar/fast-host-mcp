"""Process-wide identity, paths, request context and shared job registries."""

from __future__ import annotations

import contextvars
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

MAX_OUT = 10_000
SPILL_HEAD_CHARS = 3_000
SPILL_TAIL_CHARS = 2_000
MAX_COMBINED_OUT = 12_000
BG_MAX_FINISHED = 20


RUNTIME_ROOT = Path(os.environ.get("FAST_HOST_RUNTIME_DIR", tempfile.gettempdir() if os.name == "nt" else "/tmp"))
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


AUDIT_LOG = RUNTIME_ROOT / "fast-host-mcp-audit.jsonl"
_INIT_RUNTIME_DIR = os.environ.get("FAST_HOST_RUNTIME_DIR", "")
_INIT_AUDIT_LOG = AUDIT_LOG
AUDIT_MAX_BYTES = 2 * 1024 * 1024  # 2 MB per segment
AUDIT_BACKUPS = 3


def get_audit_log_path() -> Path:
    """Resolve active audit log path, honoring dynamic FAST_HOST_RUNTIME_DIR overrides."""
    if AUDIT_LOG != _INIT_AUDIT_LOG:
        return AUDIT_LOG
    env_dir = os.environ.get("FAST_HOST_RUNTIME_DIR", "").strip()
    if env_dir and env_dir != _INIT_RUNTIME_DIR:
        return Path(env_dir).expanduser() / "fast-host-mcp-audit.jsonl"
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
