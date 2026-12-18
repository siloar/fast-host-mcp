"""Process-wide identity, paths, request context and shared job registries."""

from __future__ import annotations

import contextvars
import os
import shutil
import threading
from pathlib import Path
from typing import Any

MAX_OUT = 28_000


RUNTIME_ROOT = Path(os.environ.get("FAST_HOST_RUNTIME_DIR", "/tmp"))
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


CUA_BIN = shutil.which("cua-driver") or str(Path.home() / ".local/bin/cua-driver")
EGO_BIN = shutil.which("ego-browser") or str(Path.home() / ".local/bin/ego-browser")
CUA_SOCK = Path.home() / "Library/Caches/cua-driver/cua-driver.sock"
OCR_BIN = shutil.which("fast-vision-ocr") or str(Path.home() / ".local/bin/fast-vision-ocr")


AUDIT_LOG = RUNTIME_ROOT / "fast-host-mcp-audit.jsonl"
AUDIT_MAX_BYTES = 2 * 1024 * 1024  # 2 MB per segment
AUDIT_BACKUPS = 3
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
