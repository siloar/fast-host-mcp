"""Local HTTP/2 gRPC bridge addon for Gemini.app (RobinService/ProcessQuery).

Responsibilities:
1. Negotiate standard HTTP/2 (`h2`) instead of `grpc-exp` in mitmproxy 12.x so
   bidirectional gRPC streaming and HTTP/2 trailers flow without dropping.
2. Observe `/assistant.mobile.robin.RobinService/ProcessQuery` streams and, when
   eligible under `smart` / `always` mode, inject the local MCP `@host ` mention
   consistently into BOTH Req Frame 1 (`f1000.f1001.f1.f1.f1`) and Req Frame 3
   (`f1007.f1`), rebuilding exact protobuf varint lengths bottom-up while
   preserving all untouched fields byte-for-byte.
3. Observe response frames (100% read-only pass-through) to bind Turn-1
   conversation IDs (`f1014.f1.f1` / `f1003.f1.f2.f1`) and arm automatic
   re-anchoring if a turn falls back to native `client:*` tools or compacts.

Strict invariants:
- Zero external dependencies beyond Python stdlib (and mitmproxy when loaded as
  an addon).
- 100% fail-safe: any parse/rewrite error emits original wire bytes untouched.
- Never log prompt contents, response contents, OAuth tokens, cookies, or PII.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict
import gzip
import http.client as http_client
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from typing import Any, Callable
from urllib.parse import quote as _url_quote

# Ensure repo root is importable when loaded via `mitmdump -s gateway/gemini_rpc_bridge.py`
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:
    from core.connectors import LOCAL_NAME
except Exception:
    LOCAL_NAME = os.environ.get("FAST_HOST_LOCAL_NAME", "win-host" if os.name == "nt" else "host")

try:
    from mitmproxy import ctx as mitm_ctx, http, tls  # type: ignore
except ImportError:  # Allow importing & unit testing outside mitmproxy's venv
    mitm_ctx = None  # type: ignore
    http = None  # type: ignore
    tls = None  # type: ignore

TARGET_HOSTS = frozenset({
    "oxygen.pa.googleapis.com",
    "robinfrontend-pa.googleapis.com",
    "webchannel-robinfrontend-pa.googleapis.com",
})

PROCESS_QUERY_PATH = "/assistant.mobile.robin.RobinService/ProcessQuery"
REGISTER_DEVICE_PATH = "/assistant.mobile.robin.notify.GeminiNotifyService/RegisterDevice"
EXECUTE_REMOTE_TOOLS_PATH = "/assistant.mobile.robin.notify.GeminiNotifyService/ExecuteRemoteTools"
EXECUTE_DEVICE_TOOLS_SUFFIX = "/ExecuteDeviceTools"
GET_USER_STATUS_SUFFIX = "/assistant.mobile.robin.RobinService/GetUserStatus"
LIST_CONVERSATIONS_SUFFIX = "/assistant.mobile.robin.RobinService/ListConversations"
LIST_CONVERSATION_TURNS_SUFFIX = "/assistant.mobile.robin.RobinService/ListConversationTurns"
GET_CONVERSATION_METADATA_SUFFIX = "/assistant.mobile.robin.RobinService/GetConversationMetadata"
UPDATE_CONVERSATION_SUFFIX = "/assistant.mobile.robin.RobinService/UpdateConversation"
DELETE_CONVERSATION_SUFFIX = "/assistant.mobile.robin.RobinService/DeleteConversation"
BATCH_DELETE_CONVERSATIONS_SUFFIX = "/assistant.mobile.robin.RobinService/BatchDeleteConversations"
ABORT_GENERATION_SUFFIX = "/assistant.mobile.robin.RobinService/AbortGeneration"
STOP_IN_PROGRESS_WORK_SUFFIX = "/assistant.mobile.robin.RobinService/StopInProgressWork"
_OBSERVED_REQ_RPC_SUFFIXES: tuple[tuple[str, str], ...] = (
    (LIST_CONVERSATION_TURNS_SUFFIX, "list_turns"),
    (GET_CONVERSATION_METADATA_SUFFIX, "get_meta"),
    (UPDATE_CONVERSATION_SUFFIX, "update_conv"),
    (DELETE_CONVERSATION_SUFFIX, "delete_conv"),
    (BATCH_DELETE_CONVERSATIONS_SUFFIX, "batch_delete"),
    (ABORT_GENERATION_SUFFIX, "abort_gen"),
    (STOP_IN_PROGRESS_WORK_SUFFIX, "stop_work"),
)
PROJECT_RPC_SUFFIXES = (
    "/assistant.mobile.robin.RobinService/ListProjects",
    "/assistant.mobile.robin.RobinService/CreateProject",
    "/assistant.mobile.robin.RobinService/GetProject",
    "/assistant.mobile.robin.RobinService/CreateProjectSource",
)
# High-ID RobinFeatureGate anchors (verified from Gemini.app RobinFeatureGate enum table):
# 67=CanUseGeminiNotebooks, 92=CanUseGeminiNotebooksAfterOptIn, 146=CanUseSkills,
# 159=CanUseMyComputer, 163=CanEditGems, 164=CanSeeMigratedGemsAsSkills,
# 175=CanUseJanusComputerUse, 198=CanAccessCustomMcps
_FEATURE_GATE_ANCHORS = frozenset({67, 92, 146, 159, 163, 164, 175, 198})
_CAP_ANCHOR_IDS = frozenset({379, 451, 453, 467, 491, 497, 506, 524, 558, 559, 579, 588, 609})
CAP_STRIP_PRESETS: dict[str, frozenset[int]] = {
    # 559 = CapabilityJanusVmCoexistence, 579 = CapabilityJanusVmFileTransfer
    "vm": frozenset({559, 579}),
    "vm_coexistence": frozenset({559, 579}),
    # 491 = RequestConnectedFolders, 559/579 = VM coexistence/transfer, 578/609 = Managed Python
    "conflict": frozenset({491, 559, 578, 579, 609}),
}

# Protobuf field paths verified against live Gemini.app ProcessQuery / RegisterDevice captures
PATH_REQ1_PROMPT: tuple[int, ...] = (1000, 1001, 1, 1, 1)
PATH_REQ1_CONV_ID: tuple[int, ...] = (1000, 1001, 1, 46, 1)
PATH_REQ1_LOCAL_TOOLS: tuple[int, ...] = (1000, 1001, 1, 51, 3, 2)
PATH_REQ1_LOCAL_CAPS: tuple[int, ...] = (1000, 1001, 1, 51, 3, 7)
PATH_REQ1_CLIENT_CTX_CAPS_A: tuple[int, ...] = (1000, 1, 6, 2)
PATH_REQ1_CLIENT_CTX_CAPS_B: tuple[int, ...] = (1000, 1001, 1, 13, 6, 2)
PATH_REQ3_PROMPT: tuple[int, ...] = (1007, 1)
PATH_REG_LOCAL_TOOLS: tuple[int, ...] = (5, 2)

PATH_RESP_EARLY_CONV_ID: tuple[int, ...] = (1014, 1, 1)
PATH_RESP_CHUNK_CONV_ID: tuple[int, ...] = (1003, 1, 2, 1)
PATH_RESP_TITLE_UPDATE: tuple[int, ...] = (1003, 1, 4, 1)
PATH_RESP_CHUNK_FINAL: tuple[int, ...] = (1003, 1, 9)
PATH_RESP_STEPS_LIVE: tuple[int, ...] = (1003, 1, 6)
PATH_RESP_STEPS_FINAL: tuple[int, ...] = (1003, 1, 8)

# Native tool-response inline binary media paths — verified from
# /Applications/Gemini.app/Contents/MacOS/Gemini (arm64 Mach-O):
# - ProcessQueryRequest.f1011 (0x3f3 @ 0x108b14298) = RobinOpResultStream.execution_result
#   -> f1 (0x108b15bbc) = RobinOpResult
#   -> f1002 (0x3ea @ 0x108515fb0) = ClientFunctionCallResult.client_function_call_result
#   -> f1[] = repeated ClientFunctionCallResult.FunctionResponse (0x108516800..0x108516a24):
#        f1=name, f2=id, f3=response (Beyond_Struct), f4=attachments[] (UserQueryAttachment)
# - ExecuteRemoteToolsRequest.f2 (0x108507cc8) = tool_result (ClientFunctionCallResult) -> f1[] -> f4
# - ExecuteDeviceToolsRequest:
#   - f2 (0x1083dbcd4) = robinOpResult (RobinOpResult) -> f1002 -> f1[] -> f4
#   - f3 (0x1083dbc14) = toolResult (ClientFunctionCallExecutionResult) -> f1[] (0x1083f45e8) -> f4
# - UserQueryAttachment (GPB 0x113d01f28, SwiftPB 0x109745048):
#   - f2 (String) = name
#   - f11 (Message) = fileRawContents (FileRawContents, SwiftPB 0x1097489d8..0x109748ad0):
#       f1 (Bytes)  = fileBytes (raw WebP/PNG/JPEG pixels)
#       f2 (String) = mimeType ("image/webp" | "image/png" | "image/jpeg")
#       f3 (Enum)   = fileSource = 2 (FileSourceToolGenerated, GPB 0x10c02b974 -> 0x10f116590)
PATH_CONT_INLINE_MEDIA: tuple[int, ...] = (1011, 1, 1002, 1, 4, 11)
PATH_PQ_ROBIN_OP_FN_RESPONSES: tuple[int, ...] = (1011, 1, 1002, 1)
PATH_EXEC_REMOTE_FN_RESPONSES: tuple[int, ...] = (2, 1)
PATH_EXEC_DEVICE_ROBIN_OP_FN_RESPONSES: tuple[int, ...] = (2, 1002, 1)
PATH_EXEC_DEVICE_TOOL_FN_RESPONSES: tuple[int, ...] = (3, 1)
FILE_SOURCE_TOOL_GENERATED = 2
MAX_VISION_MEDIA_BYTES = 512 * 1024
MAX_VISION_ATTACHMENTS_PER_RESPONSE = 8
_FHM_MEDIA_MARKER = b"_fhm_media_path"
_FHM_MEDIA_PATH_RE = re.compile(r"^/tmp/fhm-media-[A-Za-z0-9_-]{8,48}\.(?:webp|png|jpe?g)$")
_FHM_MEDIA_CANDIDATE_RE = re.compile(
    rb'(?:\\*)"_fhm_media_path(?:\\*)"\s*:\s*(?:\\*)"([^"\\\x00\r\n]{1,256})(?:\\*)"'
)

LOCAL_MCP_PREFIX = b"custom_local_mcp__"
NATIVE_FALLBACK_MARKERS = (
    b"client:run_command",
    b"client:list_dir",
    b"client:view_file",
    b"client:write_to_file",
    b"client:replace_file_content",
    b"client:grep_search",
    b"client:find_by_name",
    b"client:connect_folders",
    b"first_party_group__",
)
SUBAGENT_FALLBACK_MARKERS = (
    b"invoke_subagent",
)
COMPACTION_MARKERS = (
    b"compaction_payload",
    b"is_compacted",
    b"context_compacted",
    b"conversation_compacted",
)

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_AT_MENTION_RE = re.compile(r"(?:^|\s)@[A-Za-z0-9_-]+(?=\Z|[ \t])")
_SLASH_P_CLEAR_RE = re.compile(r"^/p\s+clear\s+(.+)$", re.DOTALL | re.IGNORECASE)
_SLASH_P_SET_RE = re.compile(r"^/p\s+([^\s]+)\s+(.+)$", re.DOTALL)
_HEX_CONV_ID_RE = re.compile(rb"c_[0-9a-f]{8,126}")
_RAW_CONV_ID_STR_RE = re.compile(r"^c_[0-9a-f]{8,}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_LEADING_MENTION_STRIP_RE = re.compile(r"^(?:@(?:host|win-host|online)\s+)+", re.IGNORECASE)
_LEADING_PROJECT_HEADER_RE = re.compile(r"^\[Project:[^\]]*(?:\]|$)\s*", re.IGNORECASE)
_LEADING_SWARM_HEADER_RE = re.compile(r"^\[Swarm:[^\]]*(?:\]|$)\s*", re.IGNORECASE)
_SWARM_TRIGGER_RE = re.compile(r"^\s*/swarm\b", re.IGNORECASE)
_AUTOMATED_SUBAGENT_PREFIX_RE = re.compile(
    r"^(?:"
    r"@online(?:\s|$)"
    r"|\[(?:automated[\s_-]*subagent|subagent(?:[\s_-]*task)?|background[\s_-]*agent|system[\s_-]+(?:message|prompt|instruction))\b[^\]]*\]?"
    r"|<(?:automated[\s_-]*subagent|subagent[\s_-]*(?:task|prompt)|system[\s_-]*(?:message|instruction|prompt))\b"
    r"|(?:you are an? (?:automated\s+)?subagent\b|this is an automated subagent\b)"
    r"|(?:【|\[|<)(?:自动子智能体|后台子智能体|子智能体(?:任务|提示|指令)?|系统(?:消息|提示|指令|自动注入))"
    r"|(?:你是(?:一个)?(?:自动|后台)?子智能体|作为(?:自动|后台)?子智能体|这是一个(?:自动|后台)?子智能体)"
    r"|(?:(?:自动|后台)?子智能体任务\s*[:：]|系统(?:消息|指令|自动注入)\s*[:：]|以下[是为]系统(?:消息|指令))"
    r")",
    re.IGNORECASE,
)
_AUTOMATED_SUBAGENT_CONTAINS_RE = re.compile(
    r"(?:"
    r"<automated[\s_-]*subagent\b"
    r"|<subagent[\s_-]*(?:task|prompt)\b"
    r"|<system[\s_-]*(?:message|instruction)\b"
    r"|<自动子智能体|<子智能体任务|<系统(?:消息|指令)>"
    r"|【(?:自动子智能体|后台子智能体|子智能体任务|系统消息|系统指令)】"
    r")",
    re.IGNORECASE,
)

DEFAULT_SWARM_HINT = (
    "[Swarm: reuse hot @Online subagents via send_message (<=20 cap); "
    "pass unique agent_id + project='<slug>'; batch(parallel=True) for read-only; disjoint file writes] "
)

PENDING_NEW_CHAT_CONV_ID = "__pending_new_chat__"
PENDING_NEW_CHAT_SCOPE_PREFIX = "__pending_new_chat__:"
PENDING_NEW_CHAT_TTL_SEC = 300.0
_PENDING_SCOPE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
IN_FLIGHT_STALE_TTL_SEC = 600.0
TITLE_UPDATE_FAIL_COOLDOWN_SEC = 10.0
_CLIENT_CANCEL_TIMEOUT_MIN_SEC = 240.0
SIDEBAR_SELECTED_PROJECT_KEY = "sidebar_selected_project"
_PROJECT_INSTRUCTION_FILES = (".fast-host.json", "AGENTS.md", "CLAUDE.md", "PROJECT.md")
_SQLITE_TIMEOUT_SEC = 2.0
_SQLITE_BUSY_MS = 2000
_CONV_PROJECTS_DDL = """
CREATE TABLE IF NOT EXISTS conv_projects (
    conv_id TEXT PRIMARY KEY,
    project_slug TEXT NOT NULL,
    updated_epoch REAL NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    title_source TEXT NOT NULL DEFAULT '',
    is_deleted INTEGER NOT NULL DEFAULT 0
)
"""
_CONV_CATALOG_DDL = """
CREATE TABLE IF NOT EXISTS conv_catalog (
    conv_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    is_agent_chat INTEGER NOT NULL DEFAULT 0,
    updated_epoch REAL NOT NULL DEFAULT 0,
    title_source TEXT NOT NULL DEFAULT '',
    is_deleted INTEGER NOT NULL DEFAULT 0
)
"""


def _is_valid_conv_id(cid: str) -> bool:
    return (
        bool(cid)
        and cid.startswith("c_")
        and 2 < len(cid) <= 128
        and not any(ch.isspace() or ch == "\x00" for ch in cid)
    )


def make_pending_new_chat_key(scope: str = "") -> str:
    """Return scoped `__pending_new_chat__:<scope>` key or legacy `__pending_new_chat__`."""
    tok = (scope or "").strip()
    if tok and _PENDING_SCOPE_RE.fullmatch(tok):
        return f"{PENDING_NEW_CHAT_SCOPE_PREFIX}{tok}"
    return PENDING_NEW_CHAT_CONV_ID


def is_pending_new_chat_key(conv_id: str) -> bool:
    cid = (conv_id or "").strip()
    return cid == PENDING_NEW_CHAT_CONV_ID or cid.startswith(PENDING_NEW_CHAT_SCOPE_PREFIX)


def _is_swarm_prompt(text: str) -> bool:
    """Strict `^/swarm\\b` solo fast-path gate (case-insensitive, leading whitespace stripped)."""
    return bool(text and _SWARM_TRIGGER_RE.match(text))


def _is_automated_subagent_or_system_prompt(text: str) -> bool:
    """Return True for automated subagent/system prompts (EN/ZH) that must not hijack user Turn-1 bindings."""
    s = (text or "").lstrip()
    if not s:
        return False
    if _AUTOMATED_SUBAGENT_PREFIX_RE.match(s) or _AUTOMATED_SUBAGENT_CONTAINS_RE.search(s):
        return True
    stripped = _LEADING_PROJECT_HEADER_RE.sub("", s).lstrip()
    if stripped and stripped != s and _AUTOMATED_SUBAGENT_PREFIX_RE.match(stripped):
        return True
    return False


def _sanitize_title(raw: str, max_chars: int = 200) -> str:
    cleaned = (raw or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if any(ord(ch) < 32 for ch in cleaned):
        return ""
    cleaned = " ".join(cleaned.split())
    while cleaned:
        updated = _LEADING_MENTION_STRIP_RE.sub("", cleaned)
        updated = _LEADING_PROJECT_HEADER_RE.sub("", updated)
        updated = _LEADING_SWARM_HEADER_RE.sub("", updated).lstrip()
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = cleaned[:max_chars].strip()
    if not cleaned or _RAW_CONV_ID_STR_RE.fullmatch(cleaned):
        return ""
    return cleaned


def _ensure_bridge_tables(conn: sqlite3.Connection) -> None:
    """Idempotently ensure conv_projects and conv_catalog exist with v2 columns."""
    conn.execute(_CONV_PROJECTS_DDL)
    cp_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_projects)").fetchall()}
    if "title" not in cp_cols:
        conn.execute("ALTER TABLE conv_projects ADD COLUMN title TEXT NOT NULL DEFAULT ''")
    if "title_source" not in cp_cols:
        conn.execute("ALTER TABLE conv_projects ADD COLUMN title_source TEXT NOT NULL DEFAULT ''")
    if "is_deleted" not in cp_cols:
        conn.execute("ALTER TABLE conv_projects ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0")

    conn.execute(_CONV_CATALOG_DDL)
    cc_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_catalog)").fetchall()}
    if "title_source" not in cc_cols:
        conn.execute("ALTER TABLE conv_catalog ADD COLUMN title_source TEXT NOT NULL DEFAULT ''")
    if "is_deleted" not in cc_cols:
        conn.execute("ALTER TABLE conv_catalog ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0")


def _make_fallback_title(prompt: str, max_chars: int = 40) -> str:
    """Return a concise single-line snippet of a user prompt (stripping @host/[Project:...] headers)."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", prompt or "")
    return _sanitize_title(cleaned, max_chars=max_chars)

MAX_GRPC_FRAME_BYTES = 50 * 1024 * 1024
MAX_TRACKED_CONVERSATIONS = 200
LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
LOG_KEEP_LINES = 1000


def _default_tmp_dir() -> Path:
    if os.name == "nt" or sys.platform == "win32":
        return Path(tempfile.gettempdir())
    return Path("/tmp")


def _default_state_path() -> Path:
    env_p = (
        os.environ.get("FAST_HOST_BRIDGE_STATE_PATH", "").strip()
        or os.environ.get("FAST_HOST_BRIDGE_STATE", "").strip()
    )
    return Path(env_p).expanduser() if env_p else (_default_tmp_dir() / "gemini-rpc-bridge-state.json")


def _default_log_path() -> Path:
    env_p = os.environ.get("FAST_HOST_BRIDGE_LOG", "").strip()
    return Path(env_p).expanduser() if env_p else (_default_tmp_dir() / "gemini-rpc-bridge.jsonl")


def default_chat_info_store_path() -> Path | None:
    env_p = os.environ.get("FAST_HOST_CHAT_INFO_STORE", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Caches"
            / "com.google.GeminiMacOS"
            / "Gemini"
            / "user1"
            / "ChatInfo2.store"
        )
    return None


DEFAULT_LOG_PATH = _default_log_path()
DEFAULT_STATE_PATH = _default_state_path()


class _ChatInfoAliasCache:
    """Thread-safe, mtime+WAL-cached read-only ZCHATUUID <-> ZROBINCONVERSATIONID map."""

    def __init__(self, store_path: Path | None = None) -> None:
        self._explicit_path = store_path
        self._lock = threading.Lock()
        self._stamp: tuple[int, int, int, int] | None = None
        self._uuid_to_robin: dict[str, str] = {}
        self._robin_to_uuids: dict[str, list[str]] = {}

    def _resolve_path(self) -> Path | None:
        if self._explicit_path is not None:
            return self._explicit_path
        return default_chat_info_store_path()

    @staticmethod
    def _compute_stamp(path: Path) -> tuple[int, int, int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        wal = path.with_name(path.name + "-wal")
        try:
            wst = wal.stat()
            wal_m, wal_s = wst.st_mtime_ns, wst.st_size
        except OSError:
            wal_m, wal_s = 0, 0
        return (st.st_mtime_ns, st.st_size, wal_m, wal_s)

    def _refresh_locked(self) -> None:
        path = self._resolve_path()
        if path is None:
            self._stamp = None
            self._uuid_to_robin.clear()
            self._robin_to_uuids.clear()
            return
        stamp = self._compute_stamp(path)
        if stamp is None:
            self._stamp = None
            self._uuid_to_robin.clear()
            self._robin_to_uuids.clear()
            return
        if stamp == self._stamp:
            return
        uuid_to_robin: dict[str, str] = {}
        robin_to_uuids: dict[str, list[str]] = {}
        try:
            uri = f"file:{_url_quote(str(path), safe='/')}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=0.25)
            try:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA busy_timeout = 200")
                rows = conn.execute(
                    "SELECT ZCHATUUID, ZROBINCONVERSATIONID FROM ZCHATINFOSTOREDMODEL "
                    "WHERE ZCHATUUID IS NOT NULL AND ZROBINCONVERSATIONID IS NOT NULL "
                    "AND ZCHATUUID != '' AND ZROBINCONVERSATIONID != ''"
                ).fetchall()
            finally:
                conn.close()
            for raw_uuid, raw_robin in rows:
                u = str(raw_uuid).strip()
                r = str(raw_robin).strip()
                if u and r and u != r:
                    uuid_to_robin[u] = r
                    robin_to_uuids.setdefault(r, []).append(u)
            self._uuid_to_robin = uuid_to_robin
            self._robin_to_uuids = robin_to_uuids
            self._stamp = stamp
        except Exception:
            pass

    def canonicalize(self, conv_id: str) -> str:
        cid = (conv_id or "").strip()
        if not cid or is_pending_new_chat_key(cid):
            return cid
        with self._lock:
            self._refresh_locked()
            mapped = self._uuid_to_robin.get(cid)
            if mapped:
                return mapped
        if self._explicit_path is None:
            proj_mod = sys.modules.get("core.projects")
            fn = getattr(proj_mod, "canonicalize_conv_id", None) if proj_mod is not None else None
            if callable(fn):
                try:
                    res = fn(cid)
                    if isinstance(res, str) and res.strip():
                        return res.strip()
                except Exception:
                    pass
        return cid

    def alias_candidates(self, conv_id: str) -> list[str]:
        cid = (conv_id or "").strip()
        if not cid or is_pending_new_chat_key(cid):
            return [cid] if cid else []
        canon = self.canonicalize(cid)
        out = [canon]
        if cid != canon:
            out.append(cid)
        with self._lock:
            self._refresh_locked()
            for u in self._robin_to_uuids.get(canon, ()):
                if u not in out:
                    out.append(u)
        return out


def default_memory_db_path() -> Path:
    env_p = os.environ.get("FAST_HOST_MEMORY_DB", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
        return base / "fast-host-mcp" / "memory_index.db"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "fast-host-mcp" / "memory_index.db"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    return base / "fast-host-mcp" / "memory_index.db"


def format_project_header(brief: dict[str, Any]) -> str:
    """Format a concise, neutral single-line project header prefix (no XML tags)."""
    slug = str(brief.get("slug") or "").strip()
    if not slug:
        return ""
    parts = [f"Project: {slug}"]
    root_path = str(brief.get("root_path") or "").strip()
    if root_path:
        parts.append(f"dir: {root_path}")
    stack = str(brief.get("stack") or "").strip()
    if stack:
        parts.append(f"stack: {stack}")
    branch = str(brief.get("git_branch") or "").strip()
    if branch:
        parts.append(f"branch: {branch}")
    instr = str(brief.get("instructions_file") or "").strip()
    if instr:
        parts.append(f"instructions: {instr}")
    open_todos = int(brief.get("open_todos") or 0)
    if open_todos > 0:
        parts.append(f"todos: {open_todos}")
    summary = " ".join(str(brief.get("summary") or "").split())[:100]
    if summary:
        parts.append(f"summary: {summary}")
    return "[" + " | ".join(parts) + "] "


# ---------------------------------------------------------------------------
# Pure-Python Protobuf Wire Codec (zero external dependencies)
# ---------------------------------------------------------------------------

def encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    shift = 0
    val = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def parse_wire_fields(buf: bytes) -> list[tuple[int, int, bytes, bytes | int]]:
    """Parse raw protobuf wire bytes into (field_num, wire_type, raw_record, value).

    - `raw_record` is the exact original byte slice for the field, allowing
      untouched/unknown fields to be preserved byte-for-byte on re-encode.
    - For wire_type == 2, `value` is the inner payload bytes.
    - For wire_type == 0, `value` is the decoded int.
    - For wire_type in (1, 5), `value` is the 8- or 4-byte fixed slice.
    """
    pos = 0
    n = len(buf)
    out: list[tuple[int, int, bytes, bytes | int]] = []
    while pos < n:
        start = pos
        tag, pos = decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 7
        if field_num == 0:
            raise ValueError("invalid protobuf field number 0")
        if wire_type == 0:
            val, pos = decode_varint(buf, pos)
            out.append((field_num, wire_type, buf[start:pos], val))
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("truncated fixed64")
            val_bytes = buf[pos : pos + 8]
            pos += 8
            out.append((field_num, wire_type, buf[start:pos], val_bytes))
        elif wire_type == 2:
            length, pos = decode_varint(buf, pos)
            if pos + length > n:
                raise ValueError("truncated length-delimited field")
            val_bytes = buf[pos : pos + length]
            pos += length
            out.append((field_num, wire_type, buf[start:pos], val_bytes))
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("truncated fixed32")
            val_bytes = buf[pos : pos + 4]
            pos += 4
            out.append((field_num, wire_type, buf[start:pos], val_bytes))
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")
    return out


def encode_ld_field(field_num: int, payload: bytes) -> bytes:
    return encode_varint((field_num << 3) | 2) + encode_varint(len(payload)) + payload


def encode_varint_field(field_num: int, value: int) -> bytes:
    return encode_varint((field_num << 3) | 0) + encode_varint(value)


def get_all_bytes_at_path(buf: bytes, path: tuple[int, ...]) -> list[bytes]:
    if not path or not buf:
        return []
    target = path[0]
    results: list[bytes] = []
    for fnum, wt, _raw, val in parse_wire_fields(buf):
        if fnum == target and wt == 2 and isinstance(val, bytes):
            if len(path) == 1:
                results.append(val)
            else:
                results.extend(get_all_bytes_at_path(val, path[1:]))
    return results


def get_bytes_at_path(buf: bytes, path: tuple[int, ...]) -> bytes | None:
    hits = get_all_bytes_at_path(buf, path)
    return hits[0] if hits else None


def get_str_at_path(buf: bytes, path: tuple[int, ...]) -> str | None:
    raw = get_bytes_at_path(buf, path)
    if raw is None:
        return None
    return raw.decode("utf-8")


def get_varint_at_path(buf: bytes, path: tuple[int, ...]) -> int | None:
    if not path or not buf:
        return None
    target = path[0]
    for fnum, wt, _raw, val in parse_wire_fields(buf):
        if fnum != target:
            continue
        if len(path) == 1 and wt == 0 and isinstance(val, int):
            return val
        if len(path) > 1 and wt == 2 and isinstance(val, bytes):
            found = get_varint_at_path(val, path[1:])
            if found is not None:
                return found
    return None


def strip_packed_varints(buf: bytes, drop: frozenset[int]) -> tuple[bytes, list[int]]:
    """Filter out enum IDs in `drop` from a protobuf packed-varint byte slice."""
    if not buf or not drop:
        return buf, []
    pos = 0
    n = len(buf)
    kept = bytearray()
    removed: list[int] = []
    while pos < n:
        val, pos = decode_varint(buf, pos)
        if val in drop:
            removed.append(val)
        else:
            kept.extend(encode_varint(val))
    if not removed:
        return buf, []
    return bytes(kept), removed


_ASCII_IDENT_RUN_RE = re.compile(rb"[A-Za-z0-9_.:/\- ]{8,}")


def _decode_packed_cap_list(buf: bytes) -> list[int] | None:
    """Return packed varint ints if `buf` looks strictly like a leaf capability enum list."""
    if len(buf) < 4 or len(buf) > 2048:
        return None
    # Reject ASCII text or parent protobuf messages containing string fields
    if _ASCII_IDENT_RUN_RE.search(buf):
        return None
    pos = 0
    n = len(buf)
    vals: list[int] = []
    try:
        while pos < n:
            v, pos = decode_varint(buf, pos)
            if v <= 0 or v > 2000:
                return None
            vals.append(v)
    except Exception:
        return None
    if len(vals) < 3:
        return None
    # Capability enum lists contain distinct IDs (unlike ASCII text / structured bytes)
    if len(set(vals)) * 5 < len(vals) * 4:
        return None
    # Require >=2 known Gemini capability IDs to avoid ever touching non-capability bytes
    if sum(1 for v in vals if v in _CAP_ANCHOR_IDS) < 2:
        return None
    return vals


def strip_caps_recursive(
    buf: bytes,
    drop: frozenset[int],
    prefix: str = "",
    depth: int = 0,
    max_depth: int = 7,
) -> tuple[bytes, dict[str, list[int]]]:
    """Recursively find and filter leaf capability packed-varint lists across a protobuf message."""
    if not buf or not drop or depth > max_depth:
        return buf, {}
    try:
        fields = parse_wire_fields(buf)
    except Exception:
        return buf, {}
    out = bytearray()
    changed = False
    hits: dict[str, list[int]] = {}
    for fnum, wt, raw, val in fields:
        if wt == 2 and isinstance(val, bytes) and val:
            path = f"{prefix}.f{fnum}" if prefix else f"f{fnum}"
            # Recurse into child messages FIRST so parent messages are never mistaken for packed varint lists
            if depth < max_depth and len(val) >= 6:
                child_new, child_hits = strip_caps_recursive(val, drop, path, depth + 1, max_depth)
                if child_hits:
                    out.extend(encode_ld_field(fnum, child_new))
                    hits.update(child_hits)
                    changed = True
                    continue
            cap_list = _decode_packed_cap_list(val)
            if cap_list is not None and any(v in drop for v in cap_list):
                new_b, rem = strip_packed_varints(val, drop)
                if rem:
                    out.extend(encode_ld_field(fnum, new_b))
                    hits[path] = rem
                    changed = True
                    continue
        out.extend(raw)
    return (bytes(out), hits) if changed else (buf, {})


def undefer_local_mcp_declarations(
    buf: bytes,
    tools_path: tuple[int, ...],
) -> tuple[bytes, int]:
    """Strip FunctionDeclaration.defer_loading (f7) on custom_local_mcp__* declarations.

    Rebuilds exact protobuf varint lengths bottom-up while preserving all other fields
    byte-for-byte. Returns `(new_buf, cleared_count)`.
    """
    if not tools_path or not buf:
        return buf, 0
    fields = parse_wire_fields(buf)
    target = tools_path[0]
    out = bytearray()
    cleared = 0
    for fnum, wt, raw, val in fields:
        if fnum == target and wt == 2 and isinstance(val, bytes):
            if len(tools_path) == 1:
                name = get_bytes_at_path(val, (1,))
                if name and name.startswith(LOCAL_MCP_PREFIX):
                    inner_fields = parse_wire_fields(val)
                    inner_out = bytearray()
                    dropped = False
                    for ifnum, iwt, iraw, ival in inner_fields:
                        if ifnum == 7 and iwt == 0 and isinstance(ival, int) and ival != 0:
                            dropped = True
                            continue
                        inner_out.extend(iraw)
                    if dropped:
                        out.extend(encode_ld_field(fnum, bytes(inner_out)))
                        cleared += 1
                        continue
            else:
                child_new, child_cleared = undefer_local_mcp_declarations(val, tools_path[1:])
                if child_cleared:
                    out.extend(encode_ld_field(fnum, child_new))
                    cleared += child_cleared
                    continue
        out.extend(raw)
    return (bytes(out), cleared) if cleared else (buf, 0)


def inject_user_feature_gates(
    buf: bytes,
    add_gates: tuple[int, ...],
) -> tuple[bytes, int, list[int], bool]:
    """Inject missing RobinFeatureGate IDs into GetUserStatusResponse.enabled_user_feature_gates.

    Returns `(new_buf, matched_field_num, injected_ids, already_present)`.
    """
    if not buf or not add_gates:
        return buf, 0, [], False
    try:
        fields = parse_wire_fields(buf)
    except Exception:
        return buf, 0, [], False

    # Case 1: packed varint field (wire_type 2) matching RobinFeatureGate anchor IDs
    out = bytearray()
    for idx, (fnum, wt, raw, val) in enumerate(fields):
        if wt == 2 and isinstance(val, bytes) and len(val) >= 8:
            vals: list[int] = []
            pos, n, ok = 0, len(val), True
            while pos < n:
                try:
                    v, pos = decode_varint(val, pos)
                except ValueError:
                    ok = False
                    break
                if v < 0 or v > 1000:
                    ok = False
                    break
                vals.append(v)
            if ok and len(vals) >= 10:
                uniq = set(vals)
                if (
                    fnum >= 10
                    and len(uniq) >= 8
                    and sum(1 for a in _FEATURE_GATE_ANCHORS if a in uniq) >= 2
                ):
                    missing = [g for g in add_gates if g not in uniq]
                    if not missing:
                        return buf, fnum, [], True
                    new_packed = val + b"".join(encode_varint(g) for g in missing)
                    out.extend(encode_ld_field(fnum, new_packed))
                    for _, _, r_tail, _ in fields[idx + 1 :]:
                        out.extend(r_tail)
                    return bytes(out), fnum, missing, False
        out.extend(raw)

    # Case 2: unpacked repeated varint field (wire_type 0)
    by_fnum: dict[int, list[int]] = {}
    for fnum, wt, _, val in fields:
        if wt == 0 and isinstance(val, int) and 0 <= val <= 1000:
            by_fnum.setdefault(fnum, []).append(val)
    for fnum, vals in by_fnum.items():
        uniq = set(vals)
        if (
            fnum >= 10
            and len(vals) >= 10
            and len(uniq) >= 8
            and sum(1 for a in _FEATURE_GATE_ANCHORS if a in uniq) >= 2
        ):
            missing = [g for g in add_gates if g not in uniq]
            if not missing:
                return buf, fnum, [], True
            extra = b"".join(encode_varint((fnum << 3) | 0) + encode_varint(g) for g in missing)
            return buf + extra, fnum, missing, False

    return buf, 0, [], False


def rewrite_bytes_at_path(
    buf: bytes,
    path: tuple[int, ...],
    transform: Callable[[bytes], bytes | None],
) -> tuple[bytes, bool]:
    """Rewrite length-delimited payload at `path`, rebuilding varint lengths bottom-up.

    Untouched fields are emitted byte-for-byte verbatim. Returns `(new_buf, changed)`.
    """
    if not path or not buf:
        return buf, False
    fields = parse_wire_fields(buf)
    target = path[0]
    changed = False
    out = bytearray()
    for fnum, wt, raw, val in fields:
        if fnum == target and wt == 2 and isinstance(val, bytes) and not changed:
            if len(path) == 1:
                replacement = transform(val)
                if replacement is not None and replacement != val:
                    out.extend(encode_ld_field(fnum, replacement))
                    changed = True
                    continue
            else:
                child_new, child_changed = rewrite_bytes_at_path(val, path[1:], transform)
                if child_changed:
                    out.extend(encode_ld_field(fnum, child_new))
                    changed = True
                    continue
        out.extend(raw)
    return (bytes(out), True) if changed else (buf, False)


def rewrite_all_bytes_at_path(
    buf: bytes,
    path: tuple[int, ...],
    transform: Callable[[bytes], bytes | None],
) -> tuple[bytes, int]:
    """Rewrite ALL matching length-delimited payloads along `path`, rebuilding lengths bottom-up.

    Unlike `rewrite_bytes_at_path` (which stops after the first match), this visits every
    repeated element along `path` (e.g. repeated `FunctionResponse` messages) while keeping
    all untouched fields byte-for-byte verbatim. Returns `(new_buf, rewrite_count)`.
    """
    if not path or not buf:
        return buf, 0
    fields = parse_wire_fields(buf)
    target = path[0]
    count = 0
    out = bytearray()
    for fnum, wt, raw, val in fields:
        if fnum == target and wt == 2 and isinstance(val, bytes):
            if len(path) == 1:
                replacement = transform(val)
                if replacement is not None and replacement != val:
                    out.extend(encode_ld_field(fnum, replacement))
                    count += 1
                    continue
            else:
                child_new, child_count = rewrite_all_bytes_at_path(val, path[1:], transform)
                if child_count > 0:
                    out.extend(encode_ld_field(fnum, child_new))
                    count += child_count
                    continue
        out.extend(raw)
    return (bytes(out), count) if count > 0 else (buf, 0)


def _looks_like_text_or_image_leaf(val: bytes) -> bool:
    if len(val) < 2:
        return True
    if (
        val.startswith(b"\x89PNG\r\n\x1a\n")
        or val.startswith(b"\xff\xd8\xff")
        or (len(val) >= 12 and val[:4] == b"RIFF" and val[8:12] == b"WEBP")
    ):
        return True
    try:
        txt = val.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not txt:
        return True
    printable = sum(1 for ch in txt if ch.isprintable() or ch in "\r\n\t")
    return (printable * 10) >= (len(txt) * 9)


def dump_wire_schema_safe(
    buf: bytes,
    *,
    depth: int = 0,
    max_depth: int = 6,
    max_fields: int = 40,
) -> dict[str, Any]:
    """Recursively extract ONLY protobuf wire structure `{field_num: {wt, len, children?}}`.

    Strict privacy invariant: NEVER emits plaintext strings, raw bytes, varint values,
    tokens, file paths, or PII.
    """
    if not buf or depth > max_depth:
        return {}
    try:
        fields = parse_wire_fields(buf)
    except Exception:
        return {}
    schema: dict[str, Any] = {}
    for fnum, wt, raw, val in fields[:max_fields]:
        key = str(fnum)
        if wt == 2 and isinstance(val, bytes):
            entry: dict[str, Any] = {"wt": 2, "len": len(val)}
            if (
                depth < max_depth
                and 2 <= len(val) <= 2 * 1024 * 1024
                and not _looks_like_text_or_image_leaf(val)
            ):
                children = dump_wire_schema_safe(
                    val, depth=depth + 1, max_depth=max_depth, max_fields=max_fields
                )
                if children:
                    entry["children"] = children
        elif wt == 0:
            entry = {"wt": 0, "len": len(raw)}
        elif wt == 1:
            entry = {"wt": 1, "len": 8}
        elif wt == 5:
            entry = {"wt": 5, "len": 4}
        else:
            entry = {"wt": wt, "len": len(raw)}

        existing = schema.get(key)
        if existing is None:
            schema[key] = entry
        else:
            existing["count"] = int(existing.get("count", 1)) + 1
            if "children" in entry and "children" not in existing:
                existing["children"] = entry["children"]
    return schema


def _collect_struct_media_paths(buf: bytes, out: list[str], depth: int = 0) -> None:
    """Recursively find Beyond_Struct / Types_Struct map entries keyed by `_fhm_media_path`."""
    if not buf or depth > 8:
        return
    try:
        fields = parse_wire_fields(buf)
    except Exception:
        return
    key_val: bytes | None = None
    val_blob: bytes | None = None
    for fnum, wt, _raw, val in fields:
        if wt != 2 or not isinstance(val, bytes):
            continue
        if fnum == 1 and val == _FHM_MEDIA_MARKER:
            key_val = val
        elif fnum == 2:
            val_blob = val
    if key_val == _FHM_MEDIA_MARKER and val_blob:
        # Struct Value typically stores string_value in f3 (or direct string bytes)
        cand_b = get_bytes_at_path(val_blob, (3,)) or val_blob
        try:
            cand = cand_b.decode("utf-8").strip()
            if cand and cand not in out:
                out.append(cand)
        except UnicodeDecodeError:
            pass
        return
    for _fnum, wt, _raw, val in fields:
        if wt == 2 and isinstance(val, bytes) and len(val) >= 4 and _FHM_MEDIA_MARKER in val:
            _collect_struct_media_paths(val, out, depth + 1)


def extract_fhm_media_candidates(resp_bytes: bytes) -> list[str]:
    """Extract unique `_fhm_media_path` candidate strings from FunctionResponse.response (`f3`) bytes."""
    if not resp_bytes or _FHM_MEDIA_MARKER not in resp_bytes:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _FHM_MEDIA_CANDIDATE_RE.finditer(resp_bytes):
        try:
            cand = m.group(1).decode("utf-8").strip()
        except UnicodeDecodeError:
            continue
        if cand and cand not in seen:
            seen.add(cand)
            out.append(cand)
    struct_hits: list[str] = []
    _collect_struct_media_paths(resp_bytes, struct_hits)
    for cand in struct_hits:
        if cand and cand not in seen:
            seen.add(cand)
            out.append(cand)
    return out


def _detect_magic_mime(data: bytes, ext: str) -> str | None:
    ext_low = ext.lower()
    if ext_low == ".webp":
        return "image/webp" if (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP") else None
    if ext_low == ".png":
        return "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else None
    if ext_low in (".jpg", ".jpeg"):
        return "image/jpeg" if data.startswith(b"\xff\xd8\xff") else None
    return None


def validate_and_load_fhm_media(raw_path: str) -> tuple[tuple[bytes, str, str] | None, str]:
    """Strictly validate `/tmp/fhm-media-<id>.<ext>` (no traversal/symlink/oversize/bad-magic) and load bytes.

    Returns `((image_bytes, mime_type, basename), "")` on success or `(None, reason_code)` on rejection.
    """
    if not isinstance(raw_path, str) or not _FHM_MEDIA_PATH_RE.fullmatch(raw_path):
        return None, "invalid_path"
    try:
        lst = os.lstat(raw_path)
    except FileNotFoundError:
        return None, "missing_file"
    except OSError:
        return None, "stat_failed"
    if stat.S_ISLNK(lst.st_mode):
        return None, "symlink_rejected"
    if not stat.S_ISREG(lst.st_mode):
        return None, "not_regular_file"

    real_path = os.path.realpath(raw_path)
    allowed_dirs = {"/tmp", "/private/tmp", os.path.realpath("/tmp")}
    if (
        os.path.dirname(real_path) not in allowed_dirs
        or os.path.basename(real_path) != os.path.basename(raw_path)
    ):
        return None, "outside_tmp"

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(raw_path, open_flags)
    except OSError:
        return None, "open_failed"
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None, "not_regular_file"
        if fst.st_size <= 0 or fst.st_size > MAX_VISION_MEDIA_BYTES:
            return None, "oversize"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_VISION_MEDIA_BYTES:
                return None, "oversize"
            chunks.append(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)

    if not data or len(data) > MAX_VISION_MEDIA_BYTES:
        return None, "oversize"
    _, ext = os.path.splitext(raw_path)
    mime = _detect_magic_mime(data, ext)
    if not mime:
        return None, "magic_mismatch"
    return (data, mime, os.path.basename(raw_path)), ""


def encode_user_query_attachment(
    image_bytes: bytes,
    mime_type: str,
    name: str = "image.webp",
    *,
    file_source: int = FILE_SOURCE_TOOL_GENERATED,
) -> bytes:
    """Build binary-verified `Assistant_Mobile_Robin_UserQueryAttachment` with `fileRawContents` (f11)."""
    raw_contents = (
        encode_ld_field(1, image_bytes)
        + encode_ld_field(2, mime_type.encode("utf-8"))
        + encode_varint_field(3, file_source)
    )
    safe_name = os.path.basename(name or "image.bin")[:128]
    return encode_ld_field(2, safe_name.encode("utf-8")) + encode_ld_field(11, raw_contents)


def inject_vision_attachments_into_payload(
    payload: bytes,
    fn_response_paths: tuple[tuple[int, ...], ...],
    *,
    unlink_after_inject: bool = False,
) -> tuple[bytes, list[dict[str, Any]], list[str]]:
    """Inject inline binary `UserQueryAttachment` (f4) into matching `FunctionResponse` messages.

    Returns `(new_payload, injected_meta_list, skip_reasons)`.
    100% fail-safe: any parse or wire error returns `(payload, [], [reason])` untouched without unlinking.
    """
    if not payload or _FHM_MEDIA_MARKER not in payload:
        return payload, [], []
    injected_meta: list[dict[str, Any]] = []
    injected_paths: list[str] = []
    skip_reasons: list[str] = []

    def _transform_fn_response(fn_resp_bytes: bytes) -> bytes | None:
        if _FHM_MEDIA_MARKER not in fn_resp_bytes:
            return None
        resp_struct = get_bytes_at_path(fn_resp_bytes, (3,))
        if not resp_struct or _FHM_MEDIA_MARKER not in resp_struct:
            return None
        candidates = extract_fhm_media_candidates(resp_struct)
        if not candidates:
            return None
        # Ensure original fn_resp_bytes is valid protobuf before appending f4
        parse_wire_fields(fn_resp_bytes)
        extra = bytearray()
        attached = 0
        for cand in candidates:
            if attached >= MAX_VISION_ATTACHMENTS_PER_RESPONSE:
                skip_reasons.append("max_attachments")
                break
            loaded, err = validate_and_load_fhm_media(cand)
            if loaded is None:
                skip_reasons.append(err or "invalid")
                continue
            img_bytes, mime, basename = loaded
            att_bytes = encode_user_query_attachment(img_bytes, mime, basename)
            extra.extend(encode_ld_field(4, att_bytes))
            attached += 1
            injected_paths.append(cand)
            injected_meta.append({"mime": mime, "bytes_len": len(img_bytes)})
        if not extra:
            return None
        return fn_resp_bytes + bytes(extra)

    cur = payload
    total_rewrites = 0
    try:
        for path in fn_response_paths:
            cur, n_rw = rewrite_all_bytes_at_path(cur, path, _transform_fn_response)
            total_rewrites += n_rw
    except Exception as exc:
        return payload, [], [f"parse_error:{type(exc).__name__}"]

    if total_rewrites <= 0 or not injected_meta:
        return payload, [], skip_reasons

    if unlink_after_inject:
        for p in injected_paths:
            try:
                os.unlink(p)
            except OSError:
                pass
    return cur, injected_meta, skip_reasons


# ---------------------------------------------------------------------------
# gRPC Frame Helpers
# ---------------------------------------------------------------------------

def encode_grpc_frame(payload: bytes, compressed: bool) -> bytes:
    wire = gzip.compress(payload) if compressed else payload
    return struct.pack(">BI", 1 if compressed else 0, len(wire)) + wire


def decode_grpc_payload(flag: int, wire_payload: bytes) -> bytes:
    if flag == 1:
        return gzip.decompress(wire_payload)
    if flag == 0:
        return wire_payload
    raise ValueError(f"unsupported gRPC compression flag {flag}")


def _extract_unary_protobuf_payloads(raw: bytes) -> list[bytes]:
    """Unwrap unary gRPC framing (compressed/uncompressed) or pass through raw protobuf.

    Valid protobuf messages never start with 0x00 or 0x01 (field number 0 is invalid),
    whereas gRPC frames always start with compression flag 0 or 1 + 4-byte length.
    Fail-silent on malformed or truncated frames.
    """
    if not raw:
        return []
    if len(raw) >= 5 and raw[0] in (0, 1):
        pos = 0
        n = len(raw)
        frames: list[bytes] = []
        while pos < n:
            if pos + 5 > n:
                return []
            flag = raw[pos]
            flen = struct.unpack(">I", raw[pos + 1 : pos + 5])[0]
            if flen > MAX_GRPC_FRAME_BYTES or pos + 5 + flen > n:
                return []
            wire = raw[pos + 5 : pos + 5 + flen]
            pos += 5 + flen
            if flag in (0, 1):
                try:
                    frames.append(decode_grpc_payload(flag, wire))
                except Exception:
                    return []
            elif flag & 0x80:
                # Ignore gRPC-Web trailer frames cleanly
                continue
            else:
                return []
        return frames
    if raw[0] in (0, 1):
        return []
    return [raw]


def parse_list_conversations_response(payload: bytes) -> list[dict[str, Any]]:
    """Parse ClientListConversationsResponse (gRPC-framed or raw protobuf) into catalog dicts.

    Verified schema:
    - Top-level repeated `f1`: conversation messages.
    - Inside each message:
      - `f1`: conversation_id (UTF-8 string starting with "c_", <= 128 chars)
      - `f2`: title (UTF-8 string, stripped & capped to 200 chars)
      - `f6.f1`: timestamp.seconds (varint int, optional; float seconds if > 1_000_000_000 else now)
      - `f15`: is_agent_chat (varint bool, optional)

    Fail-silent on malformed frames or invalid entries.
    """
    if not payload or not isinstance(payload, (bytes, bytearray, memoryview)):
        return []
    raw = bytes(payload)
    now = time.time()
    results: list[dict[str, Any]] = []
    by_id: dict[str, int] = {}

    for msg_bytes in _extract_unary_protobuf_payloads(raw):
        if not msg_bytes:
            continue
        try:
            top_fields = parse_wire_fields(msg_bytes)
        except Exception:
            continue
        for fnum, wt, _raw_rec, val in top_fields:
            if fnum != 1 or wt != 2 or not isinstance(val, bytes) or not val:
                continue
            try:
                inner_fields = parse_wire_fields(val)
            except Exception:
                continue

            conv_id = ""
            title = ""
            is_agent_chat = False
            updated_epoch = now
            conv_id_invalid = False

            for ifnum, iwt, _iraw, ival in inner_fields:
                if ifnum == 1 and iwt == 2 and isinstance(ival, bytes) and not conv_id:
                    try:
                        conv_id = ival.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        conv_id_invalid = True
                        break
                elif ifnum == 2 and iwt == 2 and isinstance(ival, bytes) and not title:
                    title = _sanitize_title(ival.decode("utf-8", errors="replace"), max_chars=200)
                elif ifnum == 6 and iwt == 2 and isinstance(ival, bytes):
                    try:
                        ts_sec = get_varint_at_path(ival, (1,))
                        if ts_sec is not None and ts_sec > 1_000_000_000:
                            updated_epoch = float(ts_sec)
                    except Exception:
                        pass
                elif ifnum == 15 and iwt == 0 and isinstance(ival, int):
                    is_agent_chat = bool(ival)

            if (
                conv_id_invalid
                or not conv_id.startswith("c_")
                or len(conv_id) <= 2
                or len(conv_id) > 128
                or any(ch.isspace() or ch == "\x00" for ch in conv_id)
            ):
                continue

            entry = {
                "conv_id": conv_id,
                "title": title,
                "is_agent_chat": is_agent_chat,
                "updated_epoch": updated_epoch,
            }
            existing_idx = by_id.get(conv_id)
            if existing_idx is None:
                by_id[conv_id] = len(results)
                results.append(entry)
            else:
                prev = results[existing_idx]
                if title and (not prev["title"] or updated_epoch >= prev["updated_epoch"]):
                    prev["title"] = title
                prev["is_agent_chat"] = bool(prev["is_agent_chat"] or is_agent_chat)
                prev["updated_epoch"] = max(float(prev["updated_epoch"]), updated_epoch)

    return results


def _collect_proto_conv_ids(buf: bytes, out: list[str], seen: set[str], depth: int = 0) -> None:
    if not buf or depth > 5:
        return
    try:
        fields = parse_wire_fields(buf)
    except Exception:
        return
    for _fnum, wt, _raw, val in fields:
        if wt != 2 or not isinstance(val, bytes) or not val:
            continue
        if len(val) <= 128 and val.startswith(b"c_"):
            try:
                cand = val.decode("utf-8").strip()
            except UnicodeDecodeError:
                cand = ""
            if _is_valid_conv_id(cand) and cand not in seen:
                seen.add(cand)
                out.append(cand)
                continue
        if depth < 5 and len(val) >= 4:
            _collect_proto_conv_ids(val, out, seen, depth + 1)


def extract_conv_ids_from_grpc_payload(payload: bytes) -> list[str]:
    """Extract unique valid `c_...` conversation IDs from a unary gRPC or raw protobuf payload.

    Checks protobuf string fields recursively (up to depth 5) AND scans for `c_[0-9a-f]{8,}`
    tokens across every unwrapped message. Fail-silent on malformed inputs.
    """
    if not payload or not isinstance(payload, (bytes, bytearray, memoryview)):
        return []
    raw = bytes(payload)
    out: list[str] = []
    seen: set[str] = set()
    for msg_bytes in _extract_unary_protobuf_payloads(raw):
        if not msg_bytes:
            continue
        _collect_proto_conv_ids(msg_bytes, out, seen, 0)
        for m in _HEX_CONV_ID_RE.finditer(msg_bytes):
            cand = m.group(0).decode("ascii", errors="ignore")
            if _is_valid_conv_id(cand) and cand not in seen:
                seen.add(cand)
                out.append(cand)
    return out


def parse_update_conversation_request(payload: bytes) -> dict[str, Any] | None:
    """Parse ROBINUpdateConversationRequest (gRPC-framed or raw protobuf) defensively.

    Verified schema:
    - `f1`: ROBINConversation (`f1`=conversationId, `f2`=title, `f4`=hidden bool)
    - `f2`: google.protobuf.FieldMask (`f1` repeated path strings)
    - `f3`: UpdateConversationFieldMask (`f1`=updateTitle, `f2`=updatePinned, `f3`=updateHidden)
    """
    if not payload or not isinstance(payload, (bytes, bytearray, memoryview)):
        return None
    raw = bytes(payload)
    for msg_bytes in _extract_unary_protobuf_payloads(raw):
        if not msg_bytes:
            continue
        try:
            conv_bytes = get_bytes_at_path(msg_bytes, (1,))
            if not conv_bytes:
                continue
            conv_id_raw = get_str_at_path(conv_bytes, (1,)) or ""
            conv_id = conv_id_raw.strip()
            if not _is_valid_conv_id(conv_id):
                continue

            title = ""
            raw_title_b = get_bytes_at_path(conv_bytes, (2,))
            if raw_title_b:
                try:
                    title = _sanitize_title(raw_title_b.decode("utf-8"), max_chars=200)
                except UnicodeDecodeError:
                    title = ""
            hidden_varint = get_varint_at_path(conv_bytes, (4,))

            f3_bytes = get_bytes_at_path(msg_bytes, (3,))
            mask_update_title = bool(get_varint_at_path(f3_bytes, (1,))) if f3_bytes else False
            mask_update_hidden = bool(get_varint_at_path(f3_bytes, (3,))) if f3_bytes else False

            mask_paths: set[str] = set()
            for mp in get_all_bytes_at_path(msg_bytes, (2, 1)):
                try:
                    p = mp.decode("utf-8").strip().lower()
                    if p:
                        mask_paths.add(p)
                except UnicodeDecodeError:
                    continue

            has_explicit_mask = (f3_bytes is not None) or bool(mask_paths)
            update_title = (
                mask_update_title
                or any(p == "title" or p.endswith(".title") for p in mask_paths)
                or (not has_explicit_mask and bool(title))
            )
            update_hidden = (
                mask_update_hidden
                or any(p == "hidden" or p.endswith(".hidden") for p in mask_paths)
                or (not has_explicit_mask and hidden_varint == 1)
            )
            return {
                "conv_id": conv_id,
                "update_title": update_title,
                "title": title,
                "update_hidden": update_hidden,
                "hidden": bool(hidden_varint),
            }
        except Exception:
            continue
    return None


def parse_title_update_from_response(payload: bytes) -> str:
    """Extract `ROBINClientGenerateResponse.titleUpdate.newTitle` (`f1003.f1.f4.f1`) defensively."""
    if not payload:
        return ""
    try:
        raw_b = get_bytes_at_path(payload, PATH_RESP_TITLE_UPDATE)
        if not raw_b:
            return ""
        return _sanitize_title(raw_b.decode("utf-8"), max_chars=200)
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Bridge Configuration & Per-Conversation / Per-Flow State
# ---------------------------------------------------------------------------

class BridgeConfig:
    def __init__(
        self,
        mode: str = "smart",
        mention: str = f"@{LOCAL_NAME} ",
        reanchor_turns: int = 0,
        strip_caps: frozenset[int] = frozenset(),
        undefer_local_mcp: bool = True,
        inject_feature_gates: tuple[int, ...] = (),
        log_path: Path = DEFAULT_LOG_PATH,
        state_path: Path = DEFAULT_STATE_PATH,
        memory_db_path: Path | None = None,
        chat_info_store_path: Path | None = None,
        swarm_hint: str = DEFAULT_SWARM_HINT,
        vision_inject: bool = False,
        dump_cont_wire_schema: bool = False,
    ) -> None:
        self.mode = mode  # smart | always | observe
        self.mention = mention
        self.reanchor_turns = reanchor_turns
        self.strip_caps = strip_caps
        self.undefer_local_mcp = undefer_local_mcp
        self.inject_feature_gates = inject_feature_gates
        self.log_path = log_path
        self.state_path = state_path
        self.memory_db_path = memory_db_path
        self.chat_info_store_path = chat_info_store_path
        self.swarm_hint = swarm_hint
        self.vision_inject = vision_inject
        self.dump_cont_wire_schema = dump_cont_wire_schema

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        mode = os.environ.get("FAST_HOST_BRIDGE_MODE", "smart").strip().lower()
        if mode not in ("smart", "always", "observe"):
            mode = "smart"
        mention = os.environ.get("FAST_HOST_BRIDGE_MENTION", f"@{LOCAL_NAME} ")
        if mention and not mention.endswith(" "):
            mention = mention + " "
        try:
            reanchor = max(0, int(os.environ.get("FAST_HOST_BRIDGE_REANCHOR_TURNS", "0")))
        except ValueError:
            reanchor = 0
        raw_caps = os.environ.get("FAST_HOST_BRIDGE_STRIP_CAPS", "").strip()
        caps: set[int] = set()
        for tok in raw_caps.split(","):
            tok = tok.strip().lower()
            if tok.isdigit():
                caps.add(int(tok))
            elif tok in CAP_STRIP_PRESETS:
                caps.update(CAP_STRIP_PRESETS[tok])
        raw_undefer = os.environ.get("FAST_HOST_BRIDGE_UNDEFER_LOCAL_MCP", "1").strip().lower()
        undefer = raw_undefer not in ("0", "false", "no", "off")
        raw_gates = os.environ.get("FAST_HOST_BRIDGE_INJECT_FEATURE_GATES", "").strip()
        gates: list[int] = []
        for tok in raw_gates.split(","):
            tok = tok.strip()
            if tok.isdigit():
                val = int(tok)
                if val not in gates:
                    gates.append(val)
        raw_store = os.environ.get("FAST_HOST_CHAT_INFO_STORE", "").strip()
        raw_swarm_hint = os.environ.get("FAST_HOST_BRIDGE_SWARM_HINT")
        if raw_swarm_hint is None:
            swarm_hint = DEFAULT_SWARM_HINT
        elif raw_swarm_hint.strip().lower() in ("0", "false", "no", "off", ""):
            swarm_hint = ""
        else:
            swarm_hint = raw_swarm_hint.strip() + " "
        raw_vision = os.environ.get("FAST_HOST_BRIDGE_VISION_INJECT", "0").strip().lower()
        vision_inject = raw_vision in ("1", "true", "yes", "on")
        raw_dump_schema = os.environ.get("FHM_DUMP_CONT_WIRE_SCHEMA", "").strip().lower()
        dump_cont_wire_schema = raw_dump_schema in ("1", "true", "yes", "on")
        return cls(
            mode=mode,
            mention=mention,
            reanchor_turns=reanchor,
            strip_caps=frozenset(caps),
            undefer_local_mcp=undefer,
            inject_feature_gates=tuple(gates),
            log_path=_default_log_path(),
            state_path=_default_state_path(),
            memory_db_path=default_memory_db_path(),
            chat_info_store_path=Path(raw_store).expanduser() if raw_store else None,
            swarm_hint=swarm_hint,
            vision_inject=vision_inject,
            dump_cont_wire_schema=dump_cont_wire_schema,
        )


class ConversationState:
    def __init__(
        self,
        turns: int = 0,
        turns_since_anchor: int = 0,
        needs_reanchor: bool = False,
        healthy_local_mcp_turns: int = 0,
        last_action: str = "pass",
        last_reason: str = "",
        last_seen: float = 0.0,
        last_project_slug: str = "",
    ) -> None:
        self.turns = turns
        self.turns_since_anchor = turns_since_anchor
        self.needs_reanchor = needs_reanchor
        self.healthy_local_mcp_turns = healthy_local_mcp_turns
        self.last_action = last_action
        self.last_reason = last_reason
        self.last_seen = last_seen
        self.last_project_slug = last_project_slug
        self.last_synced_title: str = ""  # RAM-only dedup cache (NEVER serialized to state.json!)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turns": self.turns,
            "turns_since_anchor": self.turns_since_anchor,
            "needs_reanchor": self.needs_reanchor,
            "healthy_local_mcp_turns": self.healthy_local_mcp_turns,
            "last_action": self.last_action,
            "last_reason": self.last_reason,
            "last_seen": round(self.last_seen, 3),
            "last_project_slug": self.last_project_slug,
        }


class FlowDecision:
    def __init__(self, flow_id: int, *, pending_scope: str = "") -> None:
        self.flow_id = flow_id
        self.action: str = "pass"  # inject | strip_raw | pass
        self.reason: str = "uninitialized"
        self.conv_id: str = ""
        self.has_local_mcp: bool = False
        self.local_mcp_count: int = 0
        self.anchored_on_req: bool = False
        self.frame1_seen: bool = False
        self.frame3_applied: bool = False
        self.saw_local_mcp: bool = False
        self.saw_native_fallback: bool = False
        self.saw_subagent: bool = False
        self.saw_compaction: bool = False
        self.resp_finalized: bool = False
        self.prompt_strip_prefix: str = ""
        self.prompt_prefix: str = ""
        self.project_slug: str = ""
        self.project_header_len: int = 0
        self.pending_scope: str = (pending_scope or "").strip()
        self.pending_project_slug: str = ""
        self.pending_project_source: str = ""  # "pending" | "sidebar" | "slash_p" | ""
        self.pending_project_epoch: float | None = None
        self.pending_project_key: str = PENDING_NEW_CHAT_CONV_ID
        self.pending_title: str = ""
        self.record_project_slug: str | None = None
        self.started_at: float = time.time()
        self.is_subagent_stream: bool = False
        self.swarm_triggered: bool = False
        self.swarm_hint_len: int = 0

    @property
    def has_prompt_rewrite(self) -> bool:
        return bool(self.prompt_strip_prefix or self.prompt_prefix)


# ---------------------------------------------------------------------------
# Core Decision Engine (pure Python, directly unit-testable)
# ---------------------------------------------------------------------------

class BridgeEngine:
    """Stateful decision engine & telemetry store for ProcessQuery streams."""

    def __init__(self, config: BridgeConfig | None = None) -> None:
        self.config = config or BridgeConfig.from_env()
        self.started_at = time.time()
        self._flow_seq = 0
        self._log_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._conv_projects_cols_cache: dict[str, set[str]] = {}
        self.conversations: OrderedDict[str, ConversationState] = OrderedDict()
        self._synced_titles: OrderedDict[str, str] = OrderedDict()  # RAM-only dedup cache
        self._title_sync_fail_until: OrderedDict[str, float] = OrderedDict()  # RAM-only failure cooldown
        self.in_flight_flows: dict[int, dict[str, Any]] = {}
        self.last_active_conv_id: str = ""
        self.last_active_ts: float = 0.0
        self._alias_cache = _ChatInfoAliasCache(self.config.chat_info_store_path)
        self.counters: dict[str, int] = {
            "alpn_rewrites": 0,
            "tls_ok": 0,
            "tls_fail": 0,
            "pq_total": 0,
            "injected": 0,
            "stripped_raw": 0,
            "passed": 0,
            "reanchors_armed": 0,
            "subagent_fallbacks": 0,
            "defer_cleared": 0,
            "conv_catalog_synced": 0,
            "catalog_sync_errors": 0,
            "conv_deleted": 0,
            "conv_title_updates": 0,
            "aborts_observed": 0,
            "swarm_hints": 0,
            "vision_injected": 0,
            "vision_skipped": 0,
            "upstream_fallbacks": 0,
            "upstream_recoveries": 0,
            "errors": 0,
        }
        self.upstream_mode_status: str = ""
        self.upstream_active_mode: str = ""
        self._ensure_schema_on_startup()

    def _ensure_schema_on_startup(self) -> None:
        """Idempotently migrate v2 columns if memory_index.db already exists."""
        try:
            conn = self._open_memory_db()
            if conn is None:
                return
            with closing(conn):
                with conn:
                    _ensure_bridge_tables(conn)
        except Exception:
            pass

    def canonicalize_conv_id(self, conv_id: str) -> str:
        """Canonicalize a Gemini ZCHATUUID to ZROBINCONVERSATIONID via ChatInfo2.store."""
        return self._alias_cache.canonicalize(conv_id)

    def _alias_candidates(self, conv_id: str) -> list[str]:
        return self._alias_cache.alias_candidates(conv_id)

    def _prune_stale_in_flight(self, now: float | None = None) -> int:
        ts = time.time() if now is None else now
        with self._state_lock:
            stale = [
                fid
                for fid, info in list(self.in_flight_flows.items())
                if (ts - float(info.get("started_ts", 0.0))) > IN_FLIGHT_STALE_TTL_SEC
            ]
            for fid in stale:
                self.in_flight_flows.pop(fid, None)
            return len(stale)

    def mark_flow_in_flight(self, flow_id: int, conv_id: str = "") -> None:
        now = time.time()
        cid = self.canonicalize_conv_id(conv_id) if conv_id else ""
        with self._state_lock:
            self._prune_stale_in_flight(now)
            self.in_flight_flows[flow_id] = {"conv_id": cid, "started_ts": now}

    def attach_conv_to_in_flight(self, flow_id: int, conv_id: str) -> bool:
        cid = self.canonicalize_conv_id(conv_id) if conv_id else ""
        if not cid:
            return False
        with self._state_lock:
            entry = self.in_flight_flows.get(flow_id)
            if entry is None:
                return False
            if entry.get("conv_id") != cid:
                entry["conv_id"] = cid
                return True
            return False

    def clear_flow_in_flight(self, flow_id: int) -> bool:
        with self._state_lock:
            return self.in_flight_flows.pop(flow_id, None) is not None

    def clear_in_flight_for_conv(self, conv_ids: list[str] | None = None) -> int:
        with self._state_lock:
            self._prune_stale_in_flight()
            if not conv_ids:
                cleared = len(self.in_flight_flows)
                self.in_flight_flows.clear()
                return cleared
        targets: set[str] = set()
        for raw_cid in conv_ids:
            for cand in self._alias_candidates(raw_cid):
                if cand:
                    targets.add(cand)
        with self._state_lock:
            to_remove = [
                fid
                for fid, info in list(self.in_flight_flows.items())
                if info.get("conv_id") in targets
            ]
            for fid in to_remove:
                self.in_flight_flows.pop(fid, None)
            return len(to_remove)

    def record_active_conversation(self, conv_id: str) -> bool:
        cid = self.canonicalize_conv_id(conv_id) if conv_id else ""
        if not _is_valid_conv_id(cid):
            return False
        now = time.time()
        with self._state_lock:
            changed = (cid != self.last_active_conv_id) or ((now - self.last_active_ts) >= 0.0)
            self.last_active_conv_id = cid
            self.last_active_ts = now
            return changed

    def get_busy_conv_ids(self, now: float | None = None) -> list[str]:
        with self._state_lock:
            self._prune_stale_in_flight(now)
            seen: set[str] = set()
            out: list[str] = []
            for info in self.in_flight_flows.values():
                cid = str(info.get("conv_id") or "").strip()
                if cid and cid not in seen:
                    seen.add(cid)
                    out.append(cid)
            return out

    def next_flow_id(self) -> int:
        with self._state_lock:
            self._flow_seq += 1
            return self._flow_seq

    def _get_or_create_conv(self, conv_id: str) -> ConversationState:
        with self._state_lock:
            st = self.conversations.get(conv_id)
            if st is None:
                st = ConversationState()
                self.conversations[conv_id] = st
                while len(self.conversations) > MAX_TRACKED_CONVERSATIONS:
                    self.conversations.popitem(last=False)
            else:
                self.conversations.move_to_end(conv_id)
            return st

    def _rotate_log_if_needed(self) -> None:
        path = self.config.log_path
        if not path.is_file() or path.stat().st_size <= LOG_MAX_BYTES:
            return
        lines = path.read_bytes().splitlines(keepends=True)
        tail = b"".join(lines[-LOG_KEEP_LINES:])
        tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
        try:
            tmp.write_bytes(tail)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def log_event(self, event: str, **fields: Any) -> None:
        """Append sanitized telemetry JSONL (never prompt/response text or secrets)."""
        rec = {"ts": round(time.time(), 3), "event": event, **fields}
        try:
            with self._log_lock:
                self.config.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.config.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                self._rotate_log_if_needed()
        except Exception:
            pass

    def write_state_snapshot(self) -> None:
        now = time.time()
        with self._state_lock:
            self._prune_stale_in_flight(now)
            busy_ids = self.get_busy_conv_ids(now)
            in_flight_count = len(self.in_flight_flows)
            snapshot = {
                "pid": os.getpid(),
                "started_at": round(self.started_at, 3),
                "updated_at": round(now, 3),
                "updated_ts": round(now, 3),
                "last_active_conv_id": self.last_active_conv_id,
                "last_active_ts": round(self.last_active_ts, 3),
                "busy_conv_ids": busy_ids,
                "in_flight_count": in_flight_count,
                "mode": self.config.mode,
                "mention": self.config.mention,
                "reanchor_turns": self.config.reanchor_turns,
                "strip_caps": sorted(self.config.strip_caps),
                "undefer_local_mcp": self.config.undefer_local_mcp,
                "swarm_hint_enabled": bool(self.config.swarm_hint),
                "vision_inject": self.config.vision_inject,
                "dump_cont_wire_schema": self.config.dump_cont_wire_schema,
                "upstream_mode_status": self.upstream_mode_status,
                "upstream_active_mode": self.upstream_active_mode,
                "counters": dict(self.counters),
                "conversations": {cid: st.to_dict() for cid, st in self.conversations.items()},
            }
        payload = (json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        tmp = self.config.state_path.with_name(
            f"{self.config.state_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        try:
            self.config.state_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.config.state_path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def inspect_local_mcp_tools(payload: bytes) -> tuple[bool, int]:
        """Return (has_local_mcp, count) by checking f1000.f1001.f1.f51.f3.f2[].f1."""
        tool_msgs = get_all_bytes_at_path(payload, PATH_REQ1_LOCAL_TOOLS)
        count = 0
        for msg in tool_msgs:
            name = get_bytes_at_path(msg, (1,))
            if name and name.startswith(LOCAL_MCP_PREFIX):
                count += 1
        return count > 0, count

    def _memory_db_path(self) -> Path:
        if self.config.memory_db_path is not None:
            return self.config.memory_db_path
        return default_memory_db_path()

    def _open_memory_db(self) -> sqlite3.Connection | None:
        db_path = self._memory_db_path()
        if not db_path.is_file():
            return None
        conn = sqlite3.connect(str(db_path), timeout=_SQLITE_TIMEOUT_SEC)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_MS}")
        return conn

    def _lookup_conv_project_full(
        self, conv_id: str, *, pending_scope: str = ""
    ) -> tuple[str, str, float | None, str]:
        """Return `(project_slug, source, pending_epoch, matched_pending_key)`.

        - `source` is `'conv' | 'pending' | ''`.
        - When `conv_id != ""`: canonicalizes & checks alias candidates in `conv_projects`
          (strict isolation, ignoring `is_deleted = 1`).
        - When `conv_id == ""`: checks ONLY explicit pending key(s) (`__pending_new_chat__:<scope>`
          when `pending_scope` is valid, falling back to legacy `__pending_new_chat__`),
          enforcing `age <= PENDING_NEW_CHAT_TTL_SEC`. Normal casual new chats without an explicit
          project `+ New Chat` action MUST stay standalone (never auto-bound to `sidebar_selected_project`).
        """
        cid = (conv_id or "").strip()
        try:
            conn = self._open_memory_db()
            if conn is None:
                return "", "", None, PENDING_NEW_CHAT_CONV_ID
            db_key = str(self._memory_db_path())
            with closing(conn):
                with self._state_lock:
                    cached_cols = self._conv_projects_cols_cache.get(db_key)
                if cached_cols is not None:
                    cp_cols = cached_cols
                else:
                    try:
                        cp_cols = {
                            str(r[1]) for r in conn.execute("PRAGMA table_info(conv_projects)").fetchall()
                        }
                    except Exception:
                        cp_cols = set()
                    if cp_cols:
                        with self._state_lock:
                            self._conv_projects_cols_cache[db_key] = cp_cols
                has_is_deleted = "is_deleted" in cp_cols

                if cid:
                    candidates = self._alias_candidates(cid)
                    for cand in candidates:
                        try:
                            if has_is_deleted:
                                row = conn.execute(
                                    "SELECT project_slug FROM conv_projects "
                                    "WHERE conv_id = ? AND COALESCE(is_deleted, 0) = 0 LIMIT 1",
                                    (cand,),
                                ).fetchone()
                            else:
                                row = conn.execute(
                                    "SELECT project_slug FROM conv_projects WHERE conv_id = ? LIMIT 1",
                                    (cand,),
                                ).fetchone()
                            if row and row["project_slug"]:
                                slug = str(row["project_slug"]).strip()
                                if slug:
                                    return slug, "conv", None, PENDING_NEW_CHAT_CONV_ID
                        except Exception:
                            pass
                    return "", "", None, PENDING_NEW_CHAT_CONV_ID

                now = time.time()
                scoped_key = make_pending_new_chat_key(pending_scope)
                pending_keys = (
                    [scoped_key, PENDING_NEW_CHAT_CONV_ID]
                    if scoped_key != PENDING_NEW_CHAT_CONV_ID
                    else [PENDING_NEW_CHAT_CONV_ID]
                )
                for pkey in pending_keys:
                    try:
                        if has_is_deleted:
                            row = conn.execute(
                                "SELECT project_slug, updated_epoch FROM conv_projects "
                                "WHERE conv_id = ? AND COALESCE(is_deleted, 0) = 0 LIMIT 1",
                                (pkey,),
                            ).fetchone()
                        else:
                            row = conn.execute(
                                "SELECT project_slug, updated_epoch FROM conv_projects "
                                "WHERE conv_id = ? LIMIT 1",
                                (pkey,),
                            ).fetchone()
                        if row and row["project_slug"]:
                            slug = str(row["project_slug"]).strip()
                            try:
                                pending_epoch = float(row["updated_epoch"])
                            except (TypeError, ValueError):
                                pending_epoch = 0.0
                            if (
                                slug
                                and pending_epoch > 0.0
                                and (now - pending_epoch) <= PENDING_NEW_CHAT_TTL_SEC
                            ):
                                return slug, "pending", pending_epoch, pkey
                    except Exception:
                        pass

                return "", "", None, PENDING_NEW_CHAT_CONV_ID
        except Exception:
            return "", "", None, PENDING_NEW_CHAT_CONV_ID

    def _lookup_conv_project_detail(
        self, conv_id: str, *, pending_scope: str = ""
    ) -> tuple[str, str, float | None]:
        """Return `(project_slug, source, pending_epoch)`."""
        slug, source, pending_epoch, _ = self._lookup_conv_project_full(
            conv_id, pending_scope=pending_scope
        )
        return slug, source, pending_epoch

    def _lookup_conv_project_with_source(
        self, conv_id: str, *, pending_scope: str = ""
    ) -> tuple[str, str]:
        """Return `(project_slug, source)` where source is `'conv' | 'pending' | ''`."""
        slug, source, _ = self._lookup_conv_project_detail(conv_id, pending_scope=pending_scope)
        return slug, source

    def _lookup_conv_project(self, conv_id: str, *, pending_scope: str = "") -> str:
        """Look up bound project slug for `conv_id` (or explicit Turn-1 pending project)."""
        slug, _ = self._lookup_conv_project_with_source(conv_id, pending_scope=pending_scope)
        return slug

    def upsert_conv_catalog(
        self,
        items: list[dict[str, Any]],
        *,
        title_source: str = "catalog",
    ) -> int:
        """Upsert parsed conversation entries into `conv_catalog` with v2 title_source semantics."""
        if not items:
            return 0
        src = title_source if title_source in ("manual", "catalog", "fallback", "") else "catalog"
        now = time.time()
        cleaned: list[tuple[str, str, int, float, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_cid = str(item.get("conv_id") or "").strip()
            cid = self.canonicalize_conv_id(raw_cid) if raw_cid else ""
            if not _is_valid_conv_id(cid):
                continue
            raw_title = str(item.get("title") or "")
            title = _sanitize_title(raw_title, max_chars=200)
            is_agent = 1 if item.get("is_agent_chat") else 0
            ts = now
            raw_ts = item.get("updated_epoch")
            if raw_ts is not None and raw_ts != "":
                try:
                    parsed_ts = float(raw_ts)
                    if parsed_ts > 1_000_000_000:
                        ts = parsed_ts
                except (TypeError, ValueError):
                    pass
            row_src = src if title else ""
            cleaned.append((cid, title, is_agent, ts, row_src))
        if not cleaned:
            return 0
        try:
            conn = self._open_memory_db()
            if conn is None:
                return 0
            with closing(conn):
                with conn:
                    _ensure_bridge_tables(conn)
                    conn.executemany(
                        """
                        INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                        VALUES (?, ?, ?, ?, ?, 0)
                        ON CONFLICT(conv_id) DO UPDATE SET
                            title = CASE
                                WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN conv_catalog.title
                                WHEN excluded.title = '' THEN conv_catalog.title
                                WHEN conv_catalog.title_source = 'manual' AND conv_catalog.title != '' THEN conv_catalog.title
                                WHEN excluded.title_source = 'manual' THEN excluded.title
                                WHEN excluded.title_source = 'catalog' AND conv_catalog.title_source IN ('fallback', '') THEN excluded.title
                                WHEN excluded.title_source = 'fallback' AND conv_catalog.title != '' THEN conv_catalog.title
                                WHEN conv_catalog.title = '' THEN excluded.title
                                WHEN excluded.updated_epoch >= conv_catalog.updated_epoch THEN excluded.title
                                ELSE conv_catalog.title
                            END,
                            title_source = CASE
                                WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN conv_catalog.title_source
                                WHEN excluded.title = '' THEN conv_catalog.title_source
                                WHEN conv_catalog.title_source = 'manual' AND conv_catalog.title != '' THEN 'manual'
                                WHEN excluded.title_source = 'manual' THEN 'manual'
                                WHEN excluded.title_source = 'catalog' AND conv_catalog.title_source IN ('fallback', '') THEN 'catalog'
                                WHEN excluded.title_source = 'fallback' AND conv_catalog.title != '' THEN conv_catalog.title_source
                                WHEN conv_catalog.title = '' THEN excluded.title_source
                                WHEN excluded.updated_epoch >= conv_catalog.updated_epoch THEN excluded.title_source
                                ELSE conv_catalog.title_source
                            END,
                            is_agent_chat = MAX(conv_catalog.is_agent_chat, excluded.is_agent_chat),
                            updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch),
                            is_deleted = CASE
                                WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN 1
                                ELSE 0
                            END
                        """,
                        cleaned,
                    )
            return len(cleaned)
        except Exception:
            return 0

    def _upsert_conv_catalog_fallback(
        self,
        conv_id: str,
        fallback_title: str,
        *,
        is_agent_chat: bool = False,
    ) -> bool:
        """Upsert a Turn-1 fallback title into `conv_catalog` ONLY when no title exists yet."""
        cid = self.canonicalize_conv_id((conv_id or "").strip())
        if not _is_valid_conv_id(cid):
            return False
        clean_title = _make_fallback_title(fallback_title or "", max_chars=40)
        src = "fallback" if clean_title else ""
        now = time.time()
        try:
            conn = self._open_memory_db()
            if conn is None:
                return False
            with closing(conn):
                with conn:
                    _ensure_bridge_tables(conn)
                    conn.execute(
                        """
                        INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                        VALUES (?, ?, ?, ?, ?, 0)
                        ON CONFLICT(conv_id) DO UPDATE SET
                            title = CASE
                                WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN conv_catalog.title
                                WHEN excluded.title = '' THEN conv_catalog.title
                                WHEN conv_catalog.title_source IN ('catalog', 'manual') AND conv_catalog.title != '' THEN conv_catalog.title
                                WHEN conv_catalog.title != '' THEN conv_catalog.title
                                ELSE excluded.title
                            END,
                            title_source = CASE
                                WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN conv_catalog.title_source
                                WHEN excluded.title = '' THEN conv_catalog.title_source
                                WHEN conv_catalog.title_source IN ('catalog', 'manual') AND conv_catalog.title != '' THEN conv_catalog.title_source
                                WHEN conv_catalog.title != '' THEN conv_catalog.title_source
                                ELSE excluded.title_source
                            END,
                            is_agent_chat = MAX(conv_catalog.is_agent_chat, excluded.is_agent_chat),
                            updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch),
                            is_deleted = CASE
                                WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN 1
                                ELSE 0
                            END
                        """,
                        (cid, clean_title, 1 if is_agent_chat else 0, now, src),
                    )
            return True
        except Exception:
            return False

    def _mark_conv_hidden_subagent(self, conv_id: str, title: str = "") -> bool:
        """Mark an automated @Online / subagent conversation hidden so it never pollutes sidebar unassigned_chats."""
        cid = self.canonicalize_conv_id((conv_id or "").strip())
        if not _is_valid_conv_id(cid):
            return False
        clean_title = _make_fallback_title(title or "", max_chars=40) if title else ""
        now = time.time()
        try:
            conn = self._open_memory_db()
            if conn is None:
                return False
            with closing(conn):
                with conn:
                    _ensure_bridge_tables(conn)
                    conn.execute(
                        """
                        INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                        VALUES (?, ?, 0, ?, 'subagent', 1)
                        ON CONFLICT(conv_id) DO UPDATE SET
                            title = CASE WHEN conv_catalog.title != '' THEN conv_catalog.title ELSE excluded.title END,
                            title_source = 'subagent',
                            is_deleted = 1,
                            updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch)
                        """,
                        (cid, clean_title, now),
                    )
            return True
        except Exception:
            return False

    def _touch_conv_project(self, conv_id: str) -> bool:
        """Bump `conv_projects.updated_epoch` so active chats bubble to top of sidebar list."""
        cid = (conv_id or "").strip()
        if not cid or is_pending_new_chat_key(cid):
            return False
        candidates = self._alias_candidates(cid)
        if not candidates:
            return False
        try:
            conn = self._open_memory_db()
            if conn is None:
                return False
            now = time.time()
            with closing(conn):
                with conn:
                    placeholders = ",".join("?" for _ in candidates)
                    cur = conn.execute(
                        f"UPDATE conv_projects SET updated_epoch = ? WHERE conv_id IN ({placeholders})",
                        (now, *candidates),
                    )
                    return cur.rowcount > 0
        except Exception:
            return False

    def _promote_pending_project(
        self,
        new_conv_id: str,
        slug: str,
        *,
        title: str = "",
        clear_pending: bool = True,
        expected_pending_epoch: float | None = None,
        pending_key: str = PENDING_NEW_CHAT_CONV_ID,
        is_agent_chat: bool = False,
    ) -> bool:
        """Promote Turn-1 bound project to canonical `new_conv_id`.

        Leaves `conv_projects.title` / `title_source` empty (reserved for manual renames)
        and writes the Turn-1 fallback snippet ONLY to `conv_catalog(title_source='fallback')`.
        Deletes pending key conditionally so concurrent clicks never race.
        """
        raw_cid = (new_conv_id or "").strip()
        cid = self.canonicalize_conv_id(raw_cid) if raw_cid else ""
        proj = (slug or "").strip()
        if not cid or not proj:
            return False
        target_pending_key = (
            pending_key if is_pending_new_chat_key(pending_key) else PENDING_NEW_CHAT_CONV_ID
        )
        fallback_title = _make_fallback_title(title or "", max_chars=40)
        fallback_src = "fallback" if fallback_title else ""
        now = time.time()
        try:
            conn = self._open_memory_db()
            if conn is None:
                return False
            with closing(conn):
                with conn:
                    _ensure_bridge_tables(conn)
                    conn.execute(
                        """
                        INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, title, title_source, is_deleted)
                        VALUES (?, ?, ?, '', '', 0)
                        ON CONFLICT(conv_id) DO UPDATE SET
                            project_slug = excluded.project_slug,
                            updated_epoch = excluded.updated_epoch,
                            is_deleted = 0
                        """,
                        (cid, proj, now),
                    )
                    if clear_pending:
                        if expected_pending_epoch is not None:
                            conn.execute(
                                "DELETE FROM conv_projects "
                                "WHERE conv_id = ? AND project_slug = ? AND updated_epoch = ?",
                                (target_pending_key, proj, expected_pending_epoch),
                            )
                        else:
                            conn.execute(
                                "DELETE FROM conv_projects WHERE conv_id = ? AND project_slug = ?",
                                (target_pending_key, proj),
                            )
                    if _is_valid_conv_id(cid):
                        conn.execute(
                            """
                            INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                            VALUES (?, ?, ?, ?, ?, 0)
                            ON CONFLICT(conv_id) DO UPDATE SET
                                title = CASE
                                    WHEN excluded.title = '' THEN conv_catalog.title
                                    WHEN conv_catalog.title_source IN ('catalog', 'manual') AND conv_catalog.title != '' THEN conv_catalog.title
                                    WHEN conv_catalog.title != '' THEN conv_catalog.title
                                    ELSE excluded.title
                                END,
                                title_source = CASE
                                    WHEN excluded.title = '' THEN conv_catalog.title_source
                                    WHEN conv_catalog.title_source IN ('catalog', 'manual') AND conv_catalog.title != '' THEN conv_catalog.title_source
                                    WHEN conv_catalog.title != '' THEN conv_catalog.title_source
                                    ELSE excluded.title_source
                                END,
                                is_agent_chat = MAX(conv_catalog.is_agent_chat, excluded.is_agent_chat),
                                updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch),
                                is_deleted = 0
                            """,
                            (cid, fallback_title, 1 if is_agent_chat else 0, now, fallback_src),
                        )
            return True
        except Exception:
            return False

    def _set_conv_project(self, conv_id: str, slug: str, *, pending_scope: str = "") -> bool:
        """Bind canonical `conv_id` (or pending key) to `slug` in `conv_projects`."""
        key = self.canonicalize_conv_id(conv_id) if conv_id else make_pending_new_chat_key(pending_scope)
        proj = (slug or "").strip()
        if not proj:
            return False
        try:
            conn = self._open_memory_db()
            if conn is None:
                return False
            with closing(conn):
                with conn:
                    _ensure_bridge_tables(conn)
                    conn.execute(
                        "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, title, title_source, is_deleted) "
                        "VALUES (?, ?, ?, '', '', 0) "
                        "ON CONFLICT(conv_id) DO UPDATE SET "
                        "project_slug = excluded.project_slug, updated_epoch = excluded.updated_epoch, is_deleted = 0",
                        (key, proj, time.time()),
                    )
            return True
        except Exception:
            return False

    def _clear_conv_project(self, conv_id: str, *, pending_scope: str = "") -> bool:
        """Unbind `conv_id` (or pending key when new) from `conv_projects`."""
        keys = self._alias_candidates(conv_id) if conv_id else [make_pending_new_chat_key(pending_scope)]
        if not keys:
            return False
        try:
            conn = self._open_memory_db()
            if conn is None:
                return False
            with closing(conn):
                with conn:
                    placeholders = ",".join("?" for _ in keys)
                    cur = conn.execute(
                        f"DELETE FROM conv_projects WHERE conv_id IN ({placeholders})",
                        tuple(keys),
                    )
                    return cur.rowcount > 0
        except Exception:
            return False

    def mark_conversations_deleted(self, conv_ids: list[str]) -> int:
        """Soft-delete (`is_deleted = 1`) matching conversations in conv_projects & conv_catalog."""
        canonical_unique: list[str] = []
        canonical_seen: set[str] = set()
        all_keys: set[str] = set()
        for raw_cid in conv_ids:
            cid = (raw_cid or "").strip()
            if not _is_valid_conv_id(cid):
                continue
            canon = self.canonicalize_conv_id(cid)
            if _is_valid_conv_id(canon) and canon not in canonical_seen:
                canonical_seen.add(canon)
                canonical_unique.append(canon)
            for cand in self._alias_candidates(cid):
                if _is_valid_conv_id(cand):
                    all_keys.add(cand)
        if not canonical_unique:
            return 0
        try:
            conn = self._open_memory_db()
            if conn is not None:
                with closing(conn):
                    with conn:
                        _ensure_bridge_tables(conn)
                        key_list = sorted(all_keys)
                        placeholders = ",".join("?" for _ in key_list)
                        conn.execute(
                            f"UPDATE conv_projects SET is_deleted = 1 WHERE conv_id IN ({placeholders})",
                            tuple(key_list),
                        )
                        conn.execute(
                            f"UPDATE conv_catalog SET is_deleted = 1 WHERE conv_id IN ({placeholders})",
                            tuple(key_list),
                        )
        except Exception:
            pass

        state_changed = False
        if self.clear_in_flight_for_conv(list(all_keys)) > 0:
            state_changed = True
        if self.last_active_conv_id and self.last_active_conv_id in all_keys:
            self.last_active_conv_id = ""
            state_changed = True
        with self._state_lock:
            for k in all_keys:
                self._synced_titles.pop(k, None)
                self._title_sync_fail_until.pop(k, None)
                conv_st = self.conversations.get(k)
                if conv_st is not None:
                    conv_st.last_synced_title = ""
        count = len(canonical_unique)
        self.counters["conv_deleted"] += count
        self.log_event("conv_deleted", count=count)
        if state_changed:
            self.write_state_snapshot()
        return count

    def observe_active_conv_request(self, raw: bytes, *, rpc: str = "") -> str:
        """Observe passive ListConversationTurns / GetConversationMetadata to track active chat."""
        cids = extract_conv_ids_from_grpc_payload(raw)
        if not cids:
            return ""
        cid = self.canonicalize_conv_id(cids[0])
        if not _is_valid_conv_id(cid):
            return ""
        self.record_active_conversation(cid)
        self.log_event("active_conv_obs", rpc=rpc or "unknown", conv_id=cid)
        self.write_state_snapshot()
        return cid

    def _get_synced_title(self, conv_id: str) -> str:
        with self._state_lock:
            cached = self._synced_titles.get(conv_id, "")
            if cached:
                return cached
            conv_st = self.conversations.get(conv_id)
            return conv_st.last_synced_title if conv_st is not None else ""

    def _remember_synced_title(self, conv_id: str, title: str) -> None:
        norm = _sanitize_title(title, max_chars=200)
        if not conv_id or not norm:
            return
        with self._state_lock:
            self._synced_titles[conv_id] = norm
            self._synced_titles.move_to_end(conv_id)
            while len(self._synced_titles) > MAX_TRACKED_CONVERSATIONS * 2:
                self._synced_titles.popitem(last=False)
            self._title_sync_fail_until.pop(conv_id, None)
            conv_st = self.conversations.get(conv_id)
            if conv_st is not None:
                conv_st.last_synced_title = norm

    def _is_title_sync_in_cooldown(self, conv_id: str, now: float | None = None) -> bool:
        if not conv_id:
            return False
        ts = time.monotonic() if now is None else now
        with self._state_lock:
            until = self._title_sync_fail_until.get(conv_id)
            if until is None:
                return False
            if ts < until:
                return True
            self._title_sync_fail_until.pop(conv_id, None)
            return False

    def _mark_title_sync_failed(self, conv_id: str, now: float | None = None) -> None:
        if not conv_id:
            return
        ts = time.monotonic() if now is None else now
        with self._state_lock:
            self._title_sync_fail_until[conv_id] = ts + TITLE_UPDATE_FAIL_COOLDOWN_SEC
            self._title_sync_fail_until.move_to_end(conv_id)
            while len(self._title_sync_fail_until) > MAX_TRACKED_CONVERSATIONS * 2:
                self._title_sync_fail_until.popitem(last=False)

    def observe_update_conversation_request(self, raw: bytes) -> bool:
        """Observe passive UpdateConversation request (rename title / hide conversation)."""
        parsed = parse_update_conversation_request(raw)
        if not parsed:
            return False
        raw_cid = str(parsed.get("conv_id") or "").strip()
        if not _is_valid_conv_id(raw_cid):
            return False
        canon_cid = self.canonicalize_conv_id(raw_cid)
        handled = False
        if parsed.get("update_hidden") and parsed.get("hidden"):
            self.mark_conversations_deleted([raw_cid, canon_cid])
            handled = True
        new_title = str(parsed.get("title") or "").strip()
        if parsed.get("update_title") and new_title:
            synced = self.upsert_conv_catalog(
                [{"conv_id": canon_cid, "title": new_title, "updated_epoch": time.time()}],
                title_source="catalog",
            )
            if synced > 0:
                self._remember_synced_title(canon_cid, new_title)
                self.counters["conv_title_updates"] += 1
                self.log_event("conv_title_updated", conv_id=canon_cid)
                handled = True
        return handled

    def observe_delete_conversation_request(self, raw: bytes) -> int:
        """Observe DeleteConversation / BatchDeleteConversations and mark soft-deleted."""
        cids = extract_conv_ids_from_grpc_payload(raw)
        if not cids:
            return 0
        return self.mark_conversations_deleted(cids)

    def observe_abort_request(self, raw: bytes, *, rpc: str = "") -> int:
        """Observe AbortGeneration / StopInProgressWork and clear matching in-flight flows."""
        cids = extract_conv_ids_from_grpc_payload(raw)
        cleared = self.clear_in_flight_for_conv(cids if cids else None)
        self.counters["aborts_observed"] += 1
        self.log_event("pq_abort_observed", rpc=rpc or "abort", cleared=cleared)
        if cleared > 0:
            self.write_state_snapshot()
        return cleared

    def _resolve_project_brief(self, slug_or_query: str) -> dict[str, Any] | None:
        """Resolve project metadata from `projects_registry`, `project_todos`, and disk."""
        q = (slug_or_query or "").strip()
        if not q:
            return None
        try:
            conn = self._open_memory_db()
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute(
                    "SELECT slug, root_path, stack, git_branch "
                    "FROM projects_registry WHERE slug = ? LIMIT 1",
                    (q,),
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT slug, root_path, stack, git_branch "
                        "FROM projects_registry WHERE LOWER(slug) = LOWER(?) LIMIT 1",
                        (q,),
                    ).fetchone()
                if row is None:
                    return None
                slug = str(row["slug"] or "").strip()
                root_path_str = str(row["root_path"] or "").strip()
                stack = str(row["stack"] or "").strip()
                git_branch = str(row["git_branch"] or "").strip()
                if not slug or not root_path_str:
                    return None
                root = Path(root_path_str)
                if not root.is_dir():
                    return None

                open_todos = 0
                try:
                    trow = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM project_todos "
                        "WHERE project = ? AND LOWER(COALESCE(status, 'pending')) != 'done'",
                        (slug,),
                    ).fetchone()
                    if trow is not None:
                        open_todos = int(trow["cnt"] or 0)
                except Exception:
                    open_todos = 0
        except Exception:
            return None

        instructions_file = ""
        for fname in _PROJECT_INSTRUCTION_FILES:
            try:
                if (root / fname).is_file():
                    instructions_file = fname
                    break
            except OSError:
                continue

        summary = ""
        fh_cfg = root / ".fast-host.json"
        try:
            if fh_cfg.is_file():
                cfg_data = json.loads(fh_cfg.read_text(encoding="utf-8", errors="replace"))
                if isinstance(cfg_data, dict) and isinstance(cfg_data.get("summary"), str):
                    summary = " ".join(cfg_data["summary"].split())[:100]
        except Exception:
            summary = ""

        return {
            "slug": slug,
            "root_path": root_path_str,
            "stack": stack,
            "git_branch": git_branch,
            "instructions_file": instructions_file,
            "open_todos": open_todos,
            "summary": summary,
        }

    def _apply_prompt_action(self, prompt: str, action: str) -> str:
        if action == "inject":
            return f"{self.config.mention}{prompt}"
        if action == "strip_raw":
            if prompt.startswith("!raw "):
                return prompt[5:]
            return prompt
        return prompt

    @staticmethod
    def _apply_flow_prompt_rewrite(prompt: str, state: FlowDecision) -> str:
        body = prompt
        if state.prompt_strip_prefix and body.startswith(state.prompt_strip_prefix):
            body = body[len(state.prompt_strip_prefix) :]
        if state.prompt_prefix:
            return f"{state.prompt_prefix}{body}"
        return body

    def maybe_inject_vision_into_frame(
        self,
        payload: bytes,
        *,
        flow_id: int,
        rpc: str,
        fn_response_paths: tuple[tuple[int, ...], ...],
    ) -> tuple[bytes, bool]:
        """Inject native binary vision attachments into tool-response protobuf frames (100% fail-safe)."""
        if not self.config.vision_inject or self.config.mode == "observe":
            return payload, False
        if not payload or _FHM_MEDIA_MARKER not in payload:
            return payload, False
        try:
            new_payload, injected_meta, skip_reasons = inject_vision_attachments_into_payload(
                payload, fn_response_paths, unlink_after_inject=False
            )
        except Exception as exc:
            self.counters["vision_skipped"] += 1
            self.log_event(
                "vision_inject_skipped",
                flow_id=flow_id,
                rpc=rpc,
                reasons=[f"exception:{type(exc).__name__}"],
            )
            return payload, False
        if skip_reasons:
            self.counters["vision_skipped"] += len(skip_reasons)
            self.log_event(
                "vision_inject_skipped",
                flow_id=flow_id,
                rpc=rpc,
                reasons=skip_reasons[:8],
            )
        if injected_meta:
            self.counters["vision_injected"] += len(injected_meta)
            self.log_event(
                "vision_injected",
                flow_id=flow_id,
                rpc=rpc,
                count=len(injected_meta),
                mimes=[item["mime"] for item in injected_meta],
                total_bytes=sum(int(item["bytes_len"]) for item in injected_meta),
            )
            self.write_state_snapshot()
            return new_payload, True
        return payload, False

    def decide_and_rewrite_request_frame(
        self, payload: bytes, state: FlowDecision
    ) -> tuple[bytes, bool]:
        """Inspect and optionally rewrite a decompressed ProcessQuery request frame."""
        # Case A: Req Frame 1 (`f1000.f1001.f1.f1.f1`, or agent continuation `f1000` without prompt)
        prompt1 = get_str_at_path(payload, PATH_REQ1_PROMPT)
        if prompt1 is None and not state.frame1_seen and get_bytes_at_path(payload, (1000,)) is not None:
            state.frame1_seen = True
            raw_conv_id = get_str_at_path(payload, PATH_REQ1_CONV_ID) or ""
            conv_id = self.canonicalize_conv_id(raw_conv_id) if raw_conv_id else ""
            state.conv_id = conv_id
            state.action = "pass"
            state.reason = "continuation_frame"
            self.mark_flow_in_flight(state.flow_id, conv_id=conv_id)
            if conv_id:
                self.record_active_conversation(conv_id)
            if self.config.dump_cont_wire_schema:
                self.log_event(
                    "cont_wire_schema",
                    flow_id=state.flow_id,
                    rpc="process_query_cont",
                    schema=dump_wire_schema_safe(payload),
                )
            new_payload, changed = self.maybe_inject_vision_into_frame(
                payload,
                flow_id=state.flow_id,
                rpc="process_query_cont",
                fn_response_paths=(PATH_PQ_ROBIN_OP_FN_RESPONSES,),
            )
            self.write_state_snapshot()
            return new_payload, changed

        if prompt1 is not None and not state.frame1_seen:
            state.frame1_seen = True
            self.counters["pq_total"] += 1
            raw_conv_id = get_str_at_path(payload, PATH_REQ1_CONV_ID) or ""
            conv_id = self.canonicalize_conv_id(raw_conv_id) if raw_conv_id else ""
            has_local_mcp, mcp_count = self.inspect_local_mcp_tools(payload)
            state.conv_id = conv_id
            state.has_local_mcp = has_local_mcp
            state.local_mcp_count = mcp_count

            state.is_subagent_stream = _is_automated_subagent_or_system_prompt(prompt1)
            # Always track live streaming flows (including agent continuation & non-MCP turns)
            self.mark_flow_in_flight(state.flow_id, conv_id=conv_id)
            if conv_id:
                if state.is_subagent_stream:
                    self._mark_conv_hidden_subagent(conv_id)
                else:
                    self.record_active_conversation(conv_id)

            project_eligible = (
                has_local_mcp
                and self.config.mode != "observe"
                and not prompt1.startswith("!raw ")
            )
            slash_p_strip = ""
            explicit_slash_p = False
            slash_p_cleared = False
            bound_brief: dict[str, Any] | None = None
            effective_prompt = prompt1

            if project_eligible:
                m_clear = _SLASH_P_CLEAR_RE.match(prompt1)
                if m_clear and m_clear.group(1).strip():
                    self._clear_conv_project(conv_id, pending_scope=state.pending_scope)
                    slash_p_strip = prompt1[: m_clear.start(1)]
                    slash_p_cleared = True
                    effective_prompt = m_clear.group(1)
                else:
                    m_set = _SLASH_P_SET_RE.match(prompt1)
                    if m_set and m_set.group(1).lower() != "clear" and m_set.group(2).strip():
                        cand_brief = self._resolve_project_brief(m_set.group(1))
                        if cand_brief is not None:
                            bound_brief = cand_brief
                            if conv_id:
                                self._set_conv_project(conv_id, cand_brief["slug"])
                            else:
                                state.pending_project_slug = cand_brief["slug"]
                                state.pending_project_source = "slash_p"
                                state.pending_project_epoch = None
                            slash_p_strip = prompt1[: m_set.start(2)]
                            explicit_slash_p = True
                            effective_prompt = m_set.group(2)

            action, reason, anchored = self._decide_for_prompt(effective_prompt, conv_id, has_local_mcp)
            state.action = action
            state.reason = reason
            state.anchored_on_req = anchored

            if action == "inject":
                self.counters["injected"] += 1
            elif action == "strip_raw":
                self.counters["stripped_raw"] += 1
            else:
                self.counters["passed"] += 1

            existing_conv = self.conversations.get(conv_id) if conv_id else None
            skip_project_header = action == "strip_raw" or reason in ("empty_prompt", "has_at_mention")

            looked_up_existing_bound = False
            if not conv_id:
                # Bind Turn 1 ONLY when explicitly armed via `__pending_new_chat__` (project `+ New Chat`),
                # and protect against automated subagent streams (`@Online ...` / `<Automated subagent`)
                # stealing it. Casual new chats opened without project `+` stay cleanly unbound.
                if (
                    bound_brief is None
                    and not slash_p_cleared
                    and not prompt1.startswith("!raw ")
                    and bool(effective_prompt.strip())
                    and not state.is_subagent_stream
                ):
                    bound_slug, bound_source, pending_epoch, pending_key = self._lookup_conv_project_full(
                        "", pending_scope=state.pending_scope
                    )
                    if bound_slug and bound_source == "pending":
                        bound_brief = self._resolve_project_brief(bound_slug)
                        if bound_brief is not None:
                            state.pending_project_slug = bound_brief["slug"]
                            state.pending_project_source = bound_source
                            state.pending_project_epoch = pending_epoch
                            state.pending_project_key = pending_key
            elif project_eligible and not slash_p_cleared and not skip_project_header and bound_brief is None:
                bound_slug, _bound_source, _ = self._lookup_conv_project_detail(conv_id)
                if bound_slug:
                    looked_up_existing_bound = True
                    bound_brief = self._resolve_project_brief(bound_slug)

            if conv_id and not slash_p_cleared and not explicit_slash_p:
                if looked_up_existing_bound or self._lookup_conv_project(conv_id):
                    self._touch_conv_project(conv_id)

            active_slug = bound_brief["slug"] if bound_brief is not None else ""
            should_inject_header = False
            if project_eligible and bound_brief is not None and not skip_project_header:
                is_turn1 = not conv_id
                is_first_seen = bool(conv_id) and existing_conv is None
                is_switch = existing_conv is not None and active_slug != existing_conv.last_project_slug
                is_reanchor = existing_conv is not None and existing_conv.needs_reanchor
                should_inject_header = (
                    is_turn1 or is_first_seen or is_switch or is_reanchor or explicit_slash_p
                )
            project_header = format_project_header(bound_brief) if (should_inject_header and bound_brief) else ""

            # Strict `^/swarm\b` Solo Fast-Path: ordinary prompts inject ZERO extra bytes.
            swarm_hint = ""
            if (
                project_eligible
                and not skip_project_header
                and not state.is_subagent_stream
                and self.config.swarm_hint
                and _is_swarm_prompt(effective_prompt)
            ):
                swarm_hint = self.config.swarm_hint
                state.swarm_triggered = True
                state.swarm_hint_len = len(swarm_hint)
                self.counters["swarm_hints"] += 1

            raw_strip = ""
            if action == "strip_raw" and effective_prompt.startswith("!raw "):
                raw_strip = "!raw "
            if not conv_id:
                stripped_for_title = effective_prompt[len(raw_strip) :] if raw_strip else effective_prompt
                state.pending_title = _make_fallback_title(stripped_for_title)
            state.prompt_strip_prefix = slash_p_strip + raw_strip
            mention_part = self.config.mention if action == "inject" else ""
            state.prompt_prefix = f"{mention_part}{project_header}{swarm_hint}"
            state.project_slug = active_slug
            state.project_header_len = len(project_header)

            record_project_slug: str | None = None
            if slash_p_cleared:
                record_project_slug = ""
            elif project_eligible and not skip_project_header:
                record_project_slug = active_slug
            state.record_project_slug = record_project_slug

            # Update known conversation state immediately; Turn 1 (no conv_id yet) binds on response.
            if conv_id:
                self._record_request_on_conv(
                    conv_id, action, reason, anchored, project_slug=record_project_slug
                )

            new_payload = payload
            changed = False
            if state.has_prompt_rewrite:
                def _xform(raw_b: bytes) -> bytes:
                    return self._apply_flow_prompt_rewrite(raw_b.decode("utf-8"), state).encode("utf-8")
                new_payload, changed = rewrite_bytes_at_path(new_payload, PATH_REQ1_PROMPT, _xform)

            defer_cleared = 0
            if self.config.undefer_local_mcp and has_local_mcp and self.config.mode != "observe":
                new_payload, defer_cleared = undefer_local_mcp_declarations(new_payload, PATH_REQ1_LOCAL_TOOLS)
                if defer_cleared:
                    self.counters["defer_cleared"] += defer_cleared
                    changed = True

            caps_stripped: dict[str, list[int]] = {}
            if self.config.strip_caps and has_local_mcp and self.config.mode != "observe":
                new_payload, caps_stripped = strip_caps_recursive(new_payload, self.config.strip_caps)
                if caps_stripped:
                    changed = True

            new_len = (
                len(self._apply_flow_prompt_rewrite(prompt1, state))
                if state.has_prompt_rewrite
                else len(prompt1)
            )
            self.log_event(
                "pq_frame1",
                flow_id=state.flow_id,
                conv_id=conv_id or "<new>",
                mode=self.config.mode,
                action=action,
                reason=reason,
                has_local_mcp=has_local_mcp,
                local_mcp_count=mcp_count,
                defer_cleared=defer_cleared,
                prompt_len_before=len(prompt1),
                prompt_len_after=new_len,
                project_slug=state.project_slug,
                project_header_len=state.project_header_len,
                swarm_triggered=state.swarm_triggered,
                swarm_hint_len=state.swarm_hint_len,
                caps_stripped=caps_stripped,
                rewritten=changed,
            )
            self.write_state_snapshot()
            return new_payload, changed

        # Case B: Req Frame 3 (`f1007.f1`) — apply exact Frame-1 decision consistently
        prompt3 = get_str_at_path(payload, PATH_REQ3_PROMPT)
        if prompt3 is not None and state.frame1_seen and not state.frame3_applied:
            state.frame3_applied = True
            if not state.has_prompt_rewrite:
                return payload, False
            def _xform3(raw_b: bytes) -> bytes:
                return self._apply_flow_prompt_rewrite(raw_b.decode("utf-8"), state).encode("utf-8")
            new_payload, changed = rewrite_bytes_at_path(payload, PATH_REQ3_PROMPT, _xform3)
            new_len = (
                len(self._apply_flow_prompt_rewrite(prompt3, state))
                if changed
                else len(prompt3)
            )
            self.log_event(
                "pq_frame3",
                flow_id=state.flow_id,
                conv_id=state.conv_id or "<new>",
                action=state.action,
                reason=state.reason,
                prompt_len_before=len(prompt3),
                prompt_len_after=new_len,
                rewritten=changed,
            )
            return new_payload, changed

        # Case C: Mid-stream RobinOpResultStream (`f1011.f1.f1002.f1[]`) tool-result frames on ProcessQuery
        has_robin_op_result = get_bytes_at_path(payload, (1011,)) is not None
        if self.config.dump_cont_wire_schema and (has_robin_op_result or _FHM_MEDIA_MARKER in payload):
            self.log_event(
                "cont_wire_schema",
                flow_id=state.flow_id,
                rpc="process_query_robin_op",
                schema=dump_wire_schema_safe(payload),
            )
        if has_robin_op_result and _FHM_MEDIA_MARKER in payload:
            new_payload, changed = self.maybe_inject_vision_into_frame(
                payload,
                flow_id=state.flow_id,
                rpc="process_query_robin_op",
                fn_response_paths=(PATH_PQ_ROBIN_OP_FN_RESPONSES,),
            )
            if changed:
                return new_payload, True

        return payload, False

    def _decide_for_prompt(
        self, prompt: str, conv_id: str, has_local_mcp: bool
    ) -> tuple[str, str, bool]:
        """Return (action, reason, anchored_on_req)."""
        mode = self.config.mode
        if mode == "observe":
            return "pass", "observe_mode", False

        # Gate 1: Require local MCP declarations on this turn (never touch Chat mode)
        if not has_local_mcp:
            return "pass", "no_local_mcp", False

        # Gate 2: Respect explicit user intent (!raw opt-out, manual @mention, empty)
        if not prompt.strip():
            return "pass", "empty_prompt", False

        if prompt.startswith("!raw "):
            return "strip_raw", "opt_out_raw", False

        cleaned_prompt = _FENCED_CODE_RE.sub("", prompt)
        mention_token = self.config.mention.strip().lower()
        if mention_token and re.search(
            rf"(?:^|\s){re.escape(mention_token)}(?=\Z|\s)", cleaned_prompt, re.IGNORECASE
        ):
            return "pass", "manual_host_mention", True
        if _AT_MENTION_RE.search(cleaned_prompt):
            return "pass", "has_at_mention", False

        # Gate 3: Mode-specific injection decision
        if mode == "always":
            return "inject", "always", True

        # smart mode
        if not conv_id:
            return "inject", "turn1", True

        conv = self.conversations.get(conv_id)
        if conv is None:
            # Anchor pre-existing Agent chats once after bridge start/restart.
            return "inject", "first_seen_conv", True
        if conv.needs_reanchor:
            return "inject", "needs_reanchor", True
        if self.config.reanchor_turns > 0 and conv.turns_since_anchor >= self.config.reanchor_turns:
            return "inject", "periodic_reanchor", True

        return "pass", "smart_skip", False

    def _record_request_on_conv(
        self,
        conv_id: str,
        action: str,
        reason: str,
        anchored: bool,
        *,
        project_slug: str | None = None,
    ) -> None:
        st = self._get_or_create_conv(conv_id)
        st.turns += 1
        if anchored:
            st.turns_since_anchor = 0
            st.needs_reanchor = False
        else:
            st.turns_since_anchor += 1
        st.last_action = action
        st.last_reason = reason
        st.last_seen = time.time()
        if project_slug is not None:
            st.last_project_slug = project_slug

    @staticmethod
    def _strip_lookup_skills_payload(step_blob: bytes) -> bytes:
        """Exclude `lookup_skills` skill-body text (`f13.f8` when `f13.f8.f1 == 'lookup_skills'`)
        so skill instructions mentioning `client:run_command` or `compaction` never cause
        false-positive fallback or compaction triggers."""
        try:
            f13_msgs = get_all_bytes_at_path(step_blob, (13,))
            if not f13_msgs:
                return step_blob
            kept = bytearray()
            for f13 in f13_msgs:
                for fnum, wt, raw, val in parse_wire_fields(f13):
                    if fnum == 8 and wt == 2 and isinstance(val, bytes):
                        tool_name = get_bytes_at_path(val, (1,))
                        if tool_name == b"lookup_skills":
                            continue
                    kept.extend(raw)
            return bytes(kept)
        except Exception:
            return step_blob

    def observe_response_frame(self, payload: bytes, state: FlowDecision) -> None:
        """Read-only observation of a decompressed ProcessQuery response frame."""
        # Bind conversation ID (especially important for Turn 1 new conversations!)
        if not state.conv_id:
            raw_cid = (
                get_str_at_path(payload, PATH_RESP_EARLY_CONV_ID)
                or get_str_at_path(payload, PATH_RESP_CHUNK_CONV_ID)
                or ""
            )
            cid = self.canonicalize_conv_id(raw_cid) if raw_cid else ""
            if cid:
                state.conv_id = cid
                self.attach_conv_to_in_flight(state.flow_id, cid)
                fallback_title = state.pending_title
                state.pending_title = ""
                if state.is_subagent_stream:
                    self._mark_conv_hidden_subagent(cid, title=fallback_title)
                else:
                    self.record_active_conversation(cid)
                    if state.pending_project_slug:
                        self._promote_pending_project(
                            cid,
                            state.pending_project_slug,
                            title=fallback_title,
                            clear_pending=(state.pending_project_source == "pending"),
                            expected_pending_epoch=state.pending_project_epoch,
                            pending_key=state.pending_project_key,
                            is_agent_chat=state.has_local_mcp,
                        )
                        state.pending_project_slug = ""
                        state.pending_project_source = ""
                        state.pending_project_epoch = None
                        state.pending_project_key = PENDING_NEW_CHAT_CONV_ID
                    elif state.frame1_seen and _is_valid_conv_id(cid):
                        self._upsert_conv_catalog_fallback(
                            cid,
                            fallback_title,
                            is_agent_chat=state.has_local_mcp,
                        )
                if state.frame1_seen:
                    self._record_request_on_conv(
                        cid,
                        state.action,
                        state.reason,
                        state.anchored_on_req,
                        project_slug=state.record_project_slug,
                    )
                self.write_state_snapshot()

        # Observe streaming titleUpdate (`f1003.f1.f4.f1`) defensively -> upgrade conv_catalog (skip automated subagents)
        # Deduplicate repeated identical titles across streaming chunks in memory (zero redundant SQLite/JSONL writes)
        # and apply a 10s negative-cache cooldown on transient SQLite lock/write failures.
        if state.conv_id and not state.is_subagent_stream and _is_valid_conv_id(state.conv_id):
            new_title = _sanitize_title(parse_title_update_from_response(payload), max_chars=200)
            if (
                new_title
                and new_title != self._get_synced_title(state.conv_id)
                and not self._is_title_sync_in_cooldown(state.conv_id)
            ):
                synced = self.upsert_conv_catalog(
                    [
                        {
                            "conv_id": state.conv_id,
                            "title": new_title,
                            "is_agent_chat": state.has_local_mcp,
                            "updated_epoch": time.time(),
                        }
                    ],
                    title_source="catalog",
                )
                if synced > 0:
                    self._remember_synced_title(state.conv_id, new_title)
                    self.counters["conv_title_updates"] += 1
                    self.log_event("pq_title_update", flow_id=state.flow_id, conv_id=state.conv_id)
                else:
                    self._mark_title_sync_failed(state.conv_id)

        # Inspect step blocks in f1003.f1.f6 (live) and f1003.f1.f8[] (final)
        step_blobs = (
            get_all_bytes_at_path(payload, PATH_RESP_STEPS_LIVE)
            + get_all_bytes_at_path(payload, PATH_RESP_STEPS_FINAL)
        )
        for blob in step_blobs:
            sanitized = self._strip_lookup_skills_payload(blob)
            if LOCAL_MCP_PREFIX in sanitized:
                state.saw_local_mcp = True
            if any(m in sanitized for m in NATIVE_FALLBACK_MARKERS):
                state.saw_native_fallback = True
            if any(m in sanitized for m in SUBAGENT_FALLBACK_MARKERS):
                state.saw_subagent = True
            if any(m in sanitized.lower() for m in COMPACTION_MARKERS):
                state.saw_compaction = True

        # Check top-level f1003.f1.f9 == 1 (final response chunk)
        final_flag = get_varint_at_path(payload, PATH_RESP_CHUNK_FINAL)
        if final_flag == 1:
            self.finalize_response_observation(state)

    def finalize_response_observation(self, state: FlowDecision) -> None:
        cleared = self.clear_flow_in_flight(state.flow_id)
        if state.resp_finalized:
            if cleared:
                self.write_state_snapshot()
            return
        state.resp_finalized = True
        if not state.conv_id:
            if cleared:
                self.write_state_snapshot()
            return

        conv = self._get_or_create_conv(state.conv_id)
        conv.last_seen = time.time()
        reanchor_reason = ""
        if state.saw_local_mcp:
            conv.healthy_local_mcp_turns += 1
        if state.saw_compaction:
            conv.needs_reanchor = True
            reanchor_reason = "compaction"
        elif state.saw_native_fallback and not state.saw_local_mcp:
            conv.needs_reanchor = True
            reanchor_reason = "native_fallback"
        # Note: pure `invoke_subagent` coordinator delegation (`saw_subagent=True`, `not saw_native_fallback`)
        # is normal main-chat orchestration and MUST NOT falsely arm `reanchor_armed`.

        if reanchor_reason:
            self.counters["reanchors_armed"] += 1
            self.log_event(
                "reanchor_armed",
                flow_id=state.flow_id,
                conv_id=state.conv_id,
                reason=reanchor_reason,
                saw_local_mcp=state.saw_local_mcp,
                saw_native_fallback=state.saw_native_fallback,
                saw_subagent=state.saw_subagent,
                saw_compaction=state.saw_compaction,
            )

        self.log_event(
            "pq_resp_turn",
            flow_id=state.flow_id,
            conv_id=state.conv_id,
            turns=conv.turns,
            turns_since_anchor=conv.turns_since_anchor,
            needs_reanchor=conv.needs_reanchor,
            saw_local_mcp=state.saw_local_mcp,
            saw_native_fallback=state.saw_native_fallback,
            saw_subagent=state.saw_subagent,
            saw_compaction=state.saw_compaction,
        )
        self.write_state_snapshot()


# ---------------------------------------------------------------------------
# Streaming gRPC Framers (Request Rewriter + Read-Only Response Observer)
# ---------------------------------------------------------------------------

class ProcessQueryRequestFramer:
    """Buffers split HTTP/2 DATA chunks per gRPC frame, rewrites cleanly, 100% fail-safe."""

    def __init__(self, engine: BridgeEngine, state: FlowDecision) -> None:
        self.engine = engine
        self.state = state
        self._buf = bytearray()
        self._passthrough = False

    def __call__(self, chunk: bytes) -> bytes | list[bytes]:
        if not chunk:
            if self._buf:
                leftover = bytes(self._buf)
                self._buf.clear()
                return leftover
            return b""
        if self._passthrough:
            return chunk

        self._buf.extend(chunk)
        out = bytearray()
        while len(self._buf) >= 5:
            flag = self._buf[0]
            flen = struct.unpack(">I", self._buf[1:5])[0]
            if flag not in (0, 1) or flen > MAX_GRPC_FRAME_BYTES:
                # Non-gRPC or malformed framing: immediately fail open with raw bytes
                self._passthrough = True
                out.extend(self._buf)
                self._buf.clear()
                break
            if len(self._buf) < 5 + flen:
                break
            raw_frame = bytes(self._buf[: 5 + flen])
            wire_payload = bytes(self._buf[5 : 5 + flen])
            del self._buf[: 5 + flen]
            try:
                decompressed = decode_grpc_payload(flag, wire_payload)
                rewritten, changed = self.engine.decide_and_rewrite_request_frame(
                    decompressed, self.state
                )
                if changed:
                    out.extend(encode_grpc_frame(rewritten, compressed=(flag == 1)))
                else:
                    out.extend(raw_frame)
            except Exception as exc:
                self.engine.counters["errors"] += 1
                self.engine.log_event(
                    "error",
                    stage="req_frame",
                    flow_id=self.state.flow_id,
                    err=type(exc).__name__,
                )
                out.extend(raw_frame)

        # Return [] when buffering an incomplete frame so mitmproxy does not emit empty DATA frames
        return bytes(out) if out else []


class RegisterDeviceRequestFramer:
    """Undefer local MCP declarations & optionally strip capability IDs in RegisterDevice, 100% fail-safe."""

    def __init__(self, engine: BridgeEngine, flow_id: int) -> None:
        self.engine = engine
        self.flow_id = flow_id
        self._buf = bytearray()
        self._passthrough = False

    def __call__(self, chunk: bytes) -> bytes | list[bytes]:
        if not chunk:
            if self._buf:
                leftover = bytes(self._buf)
                self._buf.clear()
                return leftover
            return b""
        if self._passthrough:
            return chunk
        self._buf.extend(chunk)
        out = bytearray()
        while len(self._buf) >= 5:
            flag = self._buf[0]
            flen = struct.unpack(">I", self._buf[1:5])[0]
            if flag not in (0, 1) or flen > MAX_GRPC_FRAME_BYTES:
                self._passthrough = True
                out.extend(self._buf)
                self._buf.clear()
                break
            if len(self._buf) < 5 + flen:
                break
            raw_frame = bytes(self._buf[: 5 + flen])
            wire_payload = bytes(self._buf[5 : 5 + flen])
            del self._buf[: 5 + flen]
            try:
                decompressed = decode_grpc_payload(flag, wire_payload)
                reg_tools = get_all_bytes_at_path(decompressed, PATH_REG_LOCAL_TOOLS)
                local_mcp_count = sum(
                    1
                    for msg in reg_tools
                    if (nm := get_bytes_at_path(msg, (1,))) and nm.startswith(LOCAL_MCP_PREFIX)
                )
                new_payload = decompressed
                defer_cleared = 0
                if self.engine.config.undefer_local_mcp and local_mcp_count:
                    new_payload, defer_cleared = undefer_local_mcp_declarations(new_payload, PATH_REG_LOCAL_TOOLS)
                    if defer_cleared:
                        self.engine.counters["defer_cleared"] += defer_cleared
                hits: dict[str, list[int]] = {}
                if self.engine.config.strip_caps:
                    new_payload, hits = strip_caps_recursive(new_payload, self.engine.config.strip_caps)
                changed = bool(defer_cleared or hits)
                self.engine.log_event(
                    "register_device",
                    flow_id=self.flow_id,
                    total_tools=len(reg_tools),
                    local_mcp_count=local_mcp_count,
                    defer_cleared=defer_cleared,
                    caps_stripped=hits,
                    rewritten=changed,
                )
                if changed:
                    self.engine.write_state_snapshot()
                    out.extend(encode_grpc_frame(new_payload, compressed=(flag == 1)))
                else:
                    out.extend(raw_frame)
            except Exception as exc:
                self.engine.counters["errors"] += 1
                self.engine.log_event("error", stage="register_device", flow_id=self.flow_id, err=type(exc).__name__)
                out.extend(raw_frame)
        return bytes(out) if out else []


class ToolResultVisionFramer:
    """Fail-safe bidi gRPC framer for ExecuteRemoteTools / ExecuteDeviceTools native vision injection."""

    def __init__(
        self,
        engine: BridgeEngine,
        flow_id: int,
        *,
        rpc: str,
        fn_response_paths: tuple[tuple[int, ...], ...],
    ) -> None:
        self.engine = engine
        self.flow_id = flow_id
        self.rpc = rpc
        self.fn_response_paths = fn_response_paths
        self._buf = bytearray()
        self._passthrough = False

    def __call__(self, chunk: bytes) -> bytes | list[bytes]:
        if not chunk:
            if self._buf:
                leftover = bytes(self._buf)
                self._buf.clear()
                return leftover
            return b""
        if self._passthrough:
            return chunk
        self._buf.extend(chunk)
        out = bytearray()
        while len(self._buf) >= 5:
            flag = self._buf[0]
            flen = struct.unpack(">I", self._buf[1:5])[0]
            if flag not in (0, 1) or flen > MAX_GRPC_FRAME_BYTES:
                self._passthrough = True
                out.extend(self._buf)
                self._buf.clear()
                break
            if len(self._buf) < 5 + flen:
                break
            raw_frame = bytes(self._buf[: 5 + flen])
            wire_payload = bytes(self._buf[5 : 5 + flen])
            del self._buf[: 5 + flen]
            try:
                decompressed = decode_grpc_payload(flag, wire_payload)
                if self.engine.config.dump_cont_wire_schema:
                    self.engine.log_event(
                        "cont_wire_schema",
                        flow_id=self.flow_id,
                        rpc=self.rpc,
                        schema=dump_wire_schema_safe(decompressed),
                    )
                rewritten, changed = self.engine.maybe_inject_vision_into_frame(
                    decompressed,
                    flow_id=self.flow_id,
                    rpc=self.rpc,
                    fn_response_paths=self.fn_response_paths,
                )
                if changed:
                    out.extend(encode_grpc_frame(rewritten, compressed=(flag == 1)))
                else:
                    out.extend(raw_frame)
            except Exception as exc:
                self.engine.counters["errors"] += 1
                self.engine.log_event(
                    "vision_inject_skipped",
                    flow_id=self.flow_id,
                    rpc=self.rpc,
                    reasons=[f"frame_error:{type(exc).__name__}"],
                )
                out.extend(raw_frame)
        return bytes(out) if out else []


class ProcessQueryResponseObserver:
    """100% read-only pass-through observer for ProcessQuery response frames."""

    def __init__(self, engine: BridgeEngine, state: FlowDecision) -> None:
        self.engine = engine
        self.state = state
        self._buf = bytearray()
        self._disabled = False

    def __call__(self, chunk: bytes) -> bytes:
        try:
            self._inspect(chunk)
        except Exception as exc:
            self._disabled = True
            self.engine.counters["errors"] += 1
            self.engine.log_event(
                "error",
                stage="resp_frame",
                flow_id=self.state.flow_id,
                err=type(exc).__name__,
            )
        return chunk

    def _inspect(self, chunk: bytes) -> None:
        if not chunk:
            self.engine.finalize_response_observation(self.state)
            return
        if self._disabled:
            return
        self._buf.extend(chunk)
        while len(self._buf) >= 5:
            flag = self._buf[0]
            flen = struct.unpack(">I", self._buf[1:5])[0]
            if flag not in (0, 1) or flen > MAX_GRPC_FRAME_BYTES:
                self._disabled = True
                self._buf.clear()
                return
            if len(self._buf) < 5 + flen:
                return
            wire_payload = bytes(self._buf[5 : 5 + flen])
            del self._buf[: 5 + flen]
            decompressed = decode_grpc_payload(flag, wire_payload)
            self.engine.observe_response_frame(decompressed, self.state)


MIHOMO_BRIDGE_PROXY = "GEMINI_BRIDGE_8899"
MIHOMO_REATTACH_HOSTS = (
    "robinfrontend-pa.googleapis.com",
    "oxygen.pa.googleapis.com",
)
UPSTREAM_PROBE_TIMEOUT_SEC = 0.3
UPSTREAM_PROBE_MIN_INTERVAL_SEC = 2.0
_UPSTREAM_MODE_RE = re.compile(
    r"^upstream:(https?)://([^:/@\s]+):(\d{1,5})(?:@([^\s]+))?$",
    re.IGNORECASE,
)


def parse_upstream_mode_spec(mode_str: str) -> tuple[str, str, int, str] | None:
    """Parse mitmproxy `upstream:http(s)://host:port[@listen]` -> `(scheme, host, port, listen_suffix)`."""
    s = (mode_str or "").strip()
    m = _UPSTREAM_MODE_RE.fullmatch(s)
    if not m:
        return None
    scheme = m.group(1).lower()
    host = m.group(2)
    port = int(m.group(3))
    if not (1 <= port <= 65535):
        return None
    listen_suffix = f"@{m.group(4)}" if m.group(4) else ""
    return scheme, host, port, listen_suffix


def probe_upstream_proxy(host: str, port: int, timeout: float = UPSTREAM_PROBE_TIMEOUT_SEC) -> bool:
    """Return True iff TCP connection to upstream proxy `(host, port)` succeeds within `timeout`."""
    if not host or not isinstance(port, int) or not (1 <= port <= 65535):
        return False
    try:
        with socket.create_connection((host, port), timeout=max(0.05, float(timeout))):
            return True
    except OSError:
        return False


def parse_scutil_proxy_output(
    text: str,
    *,
    exclude: set[tuple[str, int]] | None = None,
) -> tuple[str, int] | None:
    """Extract an active HTTP/HTTPS proxy `(host, port)` from macOS `scutil --proxy` output."""
    if not text:
        return None
    kv: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        kv[k.strip()] = v.strip()
    excl = exclude or set()
    for enable_k, host_k, port_k in (
        ("HTTPSEnable", "HTTPSProxy", "HTTPSPort"),
        ("HTTPEnable", "HTTPProxy", "HTTPPort"),
    ):
        if kv.get(enable_k) != "1":
            continue
        host = kv.get(host_k, "").strip()
        raw_port = kv.get(port_k, "").strip()
        if not host or not raw_port.isdigit():
            continue
        port = int(raw_port)
        if not (1 <= port <= 65535):
            continue
        norm_hosts = {host.lower()}
        if host.lower() in ("127.0.0.1", "localhost"):
            norm_hosts.update({"127.0.0.1", "localhost"})
        if any((h, port) in excl for h in norm_hosts):
            continue
        return host, port
    return None


def detect_macos_system_proxy(
    *,
    exclude: set[tuple[str, int]] | None = None,
    timeout: float = 1.0,
) -> tuple[str, int] | None:
    """Query macOS `scutil --proxy` read-only for an active HTTP/HTTPS system proxy."""
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["/usr/sbin/scutil", "--proxy"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return parse_scutil_proxy_output(proc.stdout, exclude=exclude)
    except Exception:
        return None


def resolve_effective_upstream_mode(
    preferred_mode: str,
    *,
    probe_fn: Callable[[str, int, float], bool] = probe_upstream_proxy,
    sys_proxy_fn: Callable[..., tuple[str, int] | None] = detect_macos_system_proxy,
    listen_host: str = "127.0.0.1",
    listen_port: int = 8899,
    timeout: float = UPSTREAM_PROBE_TIMEOUT_SEC,
) -> tuple[str, str, tuple[str, int] | None]:
    """Resolve effective mitmproxy mode: preferred upstream -> reachable macOS system proxy -> direct `regular`.

    Returns `(effective_mode_str, status, upstream_addr_or_None)`.
    """
    parsed = parse_upstream_mode_spec(preferred_mode)
    if parsed is None:
        base = (preferred_mode or "regular").strip() or "regular"
        return base, "direct_configured", None

    scheme, host, port, listen_suffix = parsed
    if probe_fn(host, port, timeout):
        return f"upstream:{scheme}://{host}:{port}{listen_suffix}", "preferred_ok", (host, port)

    exclude: set[tuple[str, int]] = {
        (listen_host.lower(), int(listen_port)),
        ("127.0.0.1", int(listen_port)),
        ("localhost", int(listen_port)),
        (host.lower(), port),
    }
    sys_proxy = sys_proxy_fn(exclude=exclude)
    if sys_proxy is not None:
        shost, sport = sys_proxy
        if probe_fn(shost, sport, timeout):
            return (
                f"upstream:http://{shost}:{sport}{listen_suffix}",
                "system_proxy_fallback",
                (shost, sport),
            )

    return f"regular{listen_suffix}", "direct_fallback", None


class _UnixHTTPConnection(http_client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 3.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


def _mihomo_request(
    sock_path: str, method: str, path: str, timeout: float = 3.0
) -> tuple[int, bytes]:
    conn = _UnixHTTPConnection(sock_path, timeout=timeout)
    try:
        conn.request(method, path, headers={"Host": "localhost"})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def select_stale_mihomo_connection_ids(payload: dict[str, Any]) -> list[str]:
    """Return Mihomo connection IDs for Gemini target-host sockets pinned off GEMINI_BRIDGE_8899."""
    stale: list[str] = []
    for item in payload.get("connections") or ():
        if not isinstance(item, dict):
            continue
        cid = item.get("id")
        meta = item.get("metadata")
        chains = item.get("chains") or ()
        if not isinstance(cid, str) or not cid or not isinstance(meta, dict):
            continue
        if meta.get("process") != "Gemini":
            continue
        host = str(meta.get("host") or "").strip().lower().split(":", 1)[0]
        if not any(host == suffix or host.endswith("." + suffix) for suffix in MIHOMO_REATTACH_HOSTS):
            continue
        if MIHOMO_BRIDGE_PROXY in chains:
            continue
        stale.append(cid)
    return stale


def reattach_mihomo_bridge(
    engine: BridgeEngine,
    sock_path: str | None = None,
    delay_sec: float = 0.0,
) -> tuple[int, int | None]:
    """Promote GEMINI_BRIDGE_8899 in Mihomo and evict stale failover Gemini connections.

    Fail-silent on any error so non-Clash environments and proxy traffic are never affected.
    Returns `(evicted_count, delay_ms)`.
    """
    try:
        if delay_sec > 0:
            time.sleep(delay_sec)
        if sock_path is None:
            sock_path = os.environ.get("FAST_HOST_BRIDGE_MIHOMO_SOCK")
            if not sock_path and hasattr(os, "getuid"):
                sock_path = f"/var/run/clash-verge-service/users/{os.getuid()}/verge-mihomo.sock"
        if not sock_path or not os.path.exists(sock_path):
            return 0, None

        status, body = _mihomo_request(
            sock_path,
            "GET",
            f"/proxies/{MIHOMO_BRIDGE_PROXY}/delay?timeout=2000&url=https://www.gstatic.com/generate_204",
            timeout=3.5,
        )
        delay_ms: int | None = None
        if status == 200:
            parsed = json.loads(body.decode("utf-8", "replace"))
            if isinstance(parsed.get("delay"), (int, float)) and parsed["delay"] > 0:
                delay_ms = int(parsed["delay"])
        if delay_ms is None:
            engine.log_event("mihomo_reattach", evicted=0, delay_ms=None)
            return 0, None

        c_status, c_body = _mihomo_request(sock_path, "GET", "/connections", timeout=2.5)
        evicted = 0
        if c_status == 200:
            conns = json.loads(c_body.decode("utf-8", "replace"))
            for cid in select_stale_mihomo_connection_ids(conns):
                try:
                    d_status, _ = _mihomo_request(sock_path, "DELETE", f"/connections/{cid}", timeout=2.0)
                    if d_status in (200, 204):
                        evicted += 1
                except Exception:
                    pass

        # Prune only genuinely stale flows (> IN_FLIGHT_STALE_TTL_SEC).
        # Never blanket-wipe healthy concurrent flows: evicted bridge streams are
        # cleared precisely by `GeminiRpcBridge.error(flow)` via `flow_id`.
        cleared_in_flight = engine._prune_stale_in_flight()
        if cleared_in_flight > 0:
            engine.write_state_snapshot()

        engine.log_event(
            "mihomo_reattach",
            evicted=evicted,
            cleared_in_flight=cleared_in_flight,
            delay_ms=delay_ms,
        )
        return evicted, delay_ms
    except Exception:
        return 0, None


# ---------------------------------------------------------------------------
# mitmproxy 12.x Addon (ALPN grpc-exp -> h2 + Streaming Hooks)
# ---------------------------------------------------------------------------

class GeminiRpcBridge:
    def __init__(self, config: BridgeConfig | None = None) -> None:
        self.engine = BridgeEngine(config=config)
        self._reattach_started = False
        self._stop_event = threading.Event()
        self._upstream_lock = threading.Lock()
        self._preferred_upstream_mode: str = os.environ.get("FAST_HOST_BRIDGE_UPSTREAM_PROXY", "").strip()
        self._active_mode: str = ""
        self._active_upstream_addr: tuple[str, int] | None = None
        self._last_upstream_probe_ts: float = 0.0
        self._event_loop: Any = None
        self.engine.write_state_snapshot()

    def _apply_mitm_mode(self, new_mode: str, ctx_obj: Any = None) -> bool:
        target_ctx = ctx_obj if ctx_obj is not None else mitm_ctx
        opts = getattr(target_ctx, "options", None)
        if opts is None:
            return False
        cur_modes = list(getattr(opts, "mode", None) or [])
        if cur_modes == [new_mode]:
            return False

        def _setter() -> None:
            try:
                opts.mode = [new_mode]
            except Exception:
                pass

        if ctx_obj is None and self._event_loop is not None:
            try:
                running_loop = None
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is self._event_loop:
                    _setter()
                else:
                    self._event_loop.call_soon_threadsafe(_setter)
                return True
            except Exception:
                pass
        _setter()
        return True

    def sync_upstream_proxy_mode(
        self,
        *,
        force: bool = False,
        ctx_obj: Any = None,
        probe_fn: Callable[[str, int, float], bool] = probe_upstream_proxy,
        sys_proxy_fn: Callable[..., tuple[str, int] | None] = detect_macos_system_proxy,
    ) -> tuple[str, str]:
        """Probe preferred upstream proxy and dynamically switch to system proxy or direct `regular`."""
        now = time.monotonic()
        target_ctx = ctx_obj if ctx_obj is not None else mitm_ctx
        with self._upstream_lock:
            if not self._preferred_upstream_mode:
                opts = getattr(target_ctx, "options", None)
                modes = list(getattr(opts, "mode", None) or []) if opts is not None else []
                if modes and parse_upstream_mode_spec(str(modes[0])) is not None:
                    self._preferred_upstream_mode = str(modes[0]).strip()
                    self._active_mode = self._preferred_upstream_mode
            if not self._preferred_upstream_mode:
                return self._active_mode or "regular", "direct_configured"
            if not force and (now - self._last_upstream_probe_ts) < UPSTREAM_PROBE_MIN_INTERVAL_SEC:
                return self._active_mode or self._preferred_upstream_mode, (
                    self.engine.upstream_mode_status or "cached"
                )
            self._last_upstream_probe_ts = now
            preferred = self._preferred_upstream_mode
            prev_mode = self._active_mode
            prev_status = self.engine.upstream_mode_status

        opts = getattr(target_ctx, "options", None)
        listen_host = str(getattr(opts, "listen_host", None) or "127.0.0.1")
        try:
            listen_port = int(getattr(opts, "listen_port", None) or 8899)
        except (TypeError, ValueError):
            listen_port = 8899

        effective_mode, status, via_addr = resolve_effective_upstream_mode(
            preferred,
            probe_fn=probe_fn,
            sys_proxy_fn=sys_proxy_fn,
            listen_host=listen_host,
            listen_port=listen_port,
        )

        changed = effective_mode != prev_mode or status != prev_status
        with self._upstream_lock:
            self._active_mode = effective_mode
            self._active_upstream_addr = via_addr
        self.engine.upstream_active_mode = effective_mode
        self.engine.upstream_mode_status = status

        if effective_mode != prev_mode:
            self._apply_mitm_mode(effective_mode, ctx_obj=ctx_obj)
            if status in ("system_proxy_fallback", "direct_fallback"):
                self.engine.counters["upstream_fallbacks"] += 1
            elif status == "preferred_ok" and prev_status in ("system_proxy_fallback", "direct_fallback"):
                self.engine.counters["upstream_recoveries"] += 1
        if changed:
            self.engine.log_event(
                "upstream_proxy_mode",
                status=status,
                mode=effective_mode,
            )
            self.engine.write_state_snapshot()
        return effective_mode, status

    def _state_heartbeat_loop(self) -> None:
        while not self._stop_event.wait(15.0):
            try:
                if self._preferred_upstream_mode:
                    self.sync_upstream_proxy_mode(force=True)
                self.engine.write_state_snapshot()
            except Exception:
                pass

    def _startup_reattach_and_probe(self) -> None:
        try:
            self.sync_upstream_proxy_mode(force=True)
        except Exception:
            pass
        reattach_mihomo_bridge(self.engine, None, 1.5)
        try:
            self.sync_upstream_proxy_mode(force=True)
        except Exception:
            pass

    def running(self) -> None:
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._event_loop = None
        if mitm_ctx is not None:
            opts = getattr(mitm_ctx, "options", None)
            modes = list(getattr(opts, "mode", None) or []) if opts is not None else []
            if modes and not self._preferred_upstream_mode and parse_upstream_mode_spec(str(modes[0])) is not None:
                self._preferred_upstream_mode = str(modes[0]).strip()
                self._active_mode = self._preferred_upstream_mode
        if self._reattach_started:
            return
        self._reattach_started = True
        threading.Thread(
            target=self._startup_reattach_and_probe,
            name="mihomo-reattach",
            daemon=True,
        ).start()
        threading.Thread(
            target=self._state_heartbeat_loop,
            name="bridge-state-heartbeat",
            daemon=True,
        ).start()

    def done(self) -> None:
        self._stop_event.set()

    def http_connect(self, flow: Any) -> None:
        """Check upstream proxy liveness on CONNECT; redirect to reachable fallback or trigger direct mode."""
        if not self._preferred_upstream_mode:
            return
        server_conn = getattr(flow, "server_conn", None)
        via = getattr(server_conn, "via", None)
        if not via:
            return
        _, status = self.sync_upstream_proxy_mode(force=False)
        if status == "system_proxy_fallback" and self._active_upstream_addr is not None:
            server_conn.via = ("http", self._active_upstream_addr)

    def server_connect_error(self, data: Any) -> None:
        """Immediately re-probe and fall back if an upstream proxy TCP connection fails."""
        server = getattr(data, "server", None)
        if server is not None and getattr(server, "via", None) and self._preferred_upstream_mode:
            self.sync_upstream_proxy_mode(force=True)

    def tls_clienthello(self, data: Any) -> None:
        """Prevent mitmproxy from negotiating `grpc-exp` (which bypasses Http2Server/Client)."""
        offers = tuple(data.context.client.alpn_offers or ())
        if b"grpc-exp" not in offers:
            return
        sni = data.context.client.sni or ""
        filtered = tuple(p for p in offers if p != b"grpc-exp")
        if b"h2" in filtered:
            data.context.client.alpn_offers = filtered
            data.context.server.alpn_offers = filtered
            data.context.client.alpn = b"h2"
        else:
            data.context.client.alpn_offers = (b"h2", *filtered)
            data.context.server.alpn_offers = (b"h2",)
            data.context.client.alpn = b"grpc-exp"
        self.engine.counters["alpn_rewrites"] += 1
        self.engine.log_event(
            "alpn_rewrite",
            sni=sni,
            client_offers=[p.decode("ascii", "ignore") for p in offers],
            server_offers=[p.decode("ascii", "ignore") for p in data.context.server.alpn_offers],
            client_target=(data.context.client.alpn or b"").decode("ascii", "ignore"),
        )

    def tls_start_server(self, data: Any) -> None:
        """Belt-and-suspenders: never offer `grpc-exp` on lazy/reused upstream connections."""
        offers = tuple(data.conn.alpn_offers or ())
        if b"grpc-exp" in offers:
            filtered = tuple(p for p in offers if p != b"grpc-exp")
            data.conn.alpn_offers = filtered if b"h2" in filtered else (b"h2", *filtered)

    def tls_established_client(self, data: Any) -> None:
        sni = data.context.client.sni or ""
        wire_alpn = data.context.client.alpn or b""
        normalized = False
        if wire_alpn == b"grpc-exp":
            data.context.client.alpn = b"h2"
            normalized = True
        if sni in TARGET_HOSTS:
            self.engine.counters["tls_ok"] += 1
            extra = {"wire_alpn": "grpc-exp"} if normalized else {}
            self.engine.log_event(
                "tls_ok",
                sni=sni,
                alpn=(data.context.client.alpn or b"").decode("ascii", "ignore"),
                server_alpn=(data.context.server.alpn or b"").decode("ascii", "ignore"),
                **extra,
            )
            self.engine.write_state_snapshot()

    def tls_failed_client(self, data: Any) -> None:
        sni = data.context.client.sni or ""
        if sni in TARGET_HOSTS:
            self.engine.counters["tls_fail"] += 1
            self.engine.log_event("tls_fail", sni=sni, err=str(data.conn.error))
            self.engine.write_state_snapshot()

    @staticmethod
    def _match_observed_req_rpc(path: str) -> str:
        clean = (path or "").split("?", 1)[0]
        for suffix, kind in _OBSERVED_REQ_RPC_SUFFIXES:
            if clean.endswith(suffix):
                return kind
        return ""

    def requestheaders(self, flow: Any) -> None:
        host = flow.request.pretty_host
        if host not in TARGET_HOSTS:
            return
        req_path = (flow.request.path or "").split("?", 1)[0]
        if flow.request.path == PROCESS_QUERY_PATH:
            fid = self.engine.next_flow_id()
            pending_scope = (flow.request.headers.get("x-fast-host-pending-scope") or "").strip()
            state = FlowDecision(flow_id=fid, pending_scope=pending_scope)
            flow.metadata["bridge_state"] = state
            # Strip content-length in case a client ever sends one before frame rewrite
            flow.request.headers.pop("content-length", None)
            flow.request.stream = ProcessQueryRequestFramer(self.engine, state)
        elif (
            flow.request.path == REGISTER_DEVICE_PATH
            and self.engine.config.mode != "observe"
            and (self.engine.config.strip_caps or self.engine.config.undefer_local_mcp)
        ):
            fid = self.engine.next_flow_id()
            flow.request.headers.pop("content-length", None)
            flow.request.stream = RegisterDeviceRequestFramer(self.engine, fid)
        elif (
            req_path == EXECUTE_REMOTE_TOOLS_PATH
            and (
                (self.engine.config.vision_inject and self.engine.config.mode != "observe")
                or self.engine.config.dump_cont_wire_schema
            )
        ):
            fid = self.engine.next_flow_id()
            flow.request.headers.pop("content-length", None)
            flow.request.stream = ToolResultVisionFramer(
                self.engine,
                fid,
                rpc="execute_remote_tools",
                fn_response_paths=(PATH_EXEC_REMOTE_FN_RESPONSES,),
            )
        elif (
            req_path.endswith(EXECUTE_DEVICE_TOOLS_SUFFIX)
            and (
                (self.engine.config.vision_inject and self.engine.config.mode != "observe")
                or self.engine.config.dump_cont_wire_schema
            )
        ):
            fid = self.engine.next_flow_id()
            flow.request.headers.pop("content-length", None)
            flow.request.stream = ToolResultVisionFramer(
                self.engine,
                fid,
                rpc="execute_device_tools",
                fn_response_paths=(
                    PATH_EXEC_DEVICE_ROBIN_OP_FN_RESPONSES,
                    PATH_EXEC_DEVICE_TOOL_FN_RESPONSES,
                ),
            )
        elif (obs_rpc := self._match_observed_req_rpc(req_path)):
            # Buffer small unary RobinService requests read-only so request() can observe them
            flow.metadata["bridge_observe_req_rpc"] = obs_rpc
        else:
            # Zero buffering on all other target RPCs
            flow.request.stream = True

    def request(self, flow: Any) -> None:
        host = getattr(flow.request, "pretty_host", "")
        if host not in TARGET_HOSTS:
            return
        rpc_kind = flow.metadata.get("bridge_observe_req_rpc")
        if not rpc_kind:
            rpc_kind = self._match_observed_req_rpc(getattr(flow.request, "path", "") or "")
        if not rpc_kind:
            return
        try:
            raw = flow.request.content or b""
            if rpc_kind in ("list_turns", "get_meta"):
                self.engine.observe_active_conv_request(raw, rpc=rpc_kind)
            elif rpc_kind == "update_conv":
                self.engine.observe_update_conversation_request(raw)
            elif rpc_kind in ("delete_conv", "batch_delete"):
                self.engine.observe_delete_conversation_request(raw)
            elif rpc_kind in ("abort_gen", "stop_work"):
                self.engine.observe_abort_request(raw, rpc=rpc_kind)
        except Exception:
            pass

    def responseheaders(self, flow: Any) -> None:
        host = flow.request.pretty_host
        if host not in TARGET_HOSTS or not flow.response:
            return
        state = flow.metadata.get("bridge_state")
        req_path = (flow.request.path or "").split("?", 1)[0]
        if state is not None and flow.request.path == PROCESS_QUERY_PATH:
            flow.response.stream = ProcessQueryResponseObserver(self.engine, state)
        elif req_path.endswith(LIST_CONVERSATIONS_SUFFIX):
            # Buffer unary ListConversations response so response() can observe it read-only
            flow.metadata["bridge_observe_list_conversations"] = True
        elif (
            self.engine.config.inject_feature_gates
            and self.engine.config.mode != "observe"
            and flow.request.path.endswith(GET_USER_STATUS_SUFFIX)
        ):
            flow.metadata["bridge_inject_gates"] = True
            flow.response.headers.pop("content-length", None)
        elif self.engine.config.inject_feature_gates and any(
            k in flow.request.path.lower() for k in ("project", "notebook", "space")
        ):
            flow.metadata["bridge_observe_project_rpc"] = True
            flow.response.stream = True
        else:
            flow.response.stream = True

    def response(self, flow: Any) -> None:
        if flow.metadata.get("bridge_observe_list_conversations") and flow.response:
            try:
                status_code = int(getattr(flow.response, "status_code", 200) or 0)
                if 200 <= status_code < 300:
                    raw = flow.response.content or b""
                    items = parse_list_conversations_response(raw)
                    if items:
                        synced = self.engine.upsert_conv_catalog(items)
                        if synced > 0:
                            self.engine.counters["conv_catalog_synced"] += synced
                            self.engine.log_event("conv_catalog_sync", count=synced)
            except Exception as exc:
                self.engine.counters["catalog_sync_errors"] = self.engine.counters.get("catalog_sync_errors", 0) + 1
                self.engine.log_event("conv_catalog_sync_err", error=type(exc).__name__)
            return
        if flow.metadata.get("bridge_inject_gates") and flow.response:
            raw = flow.response.content or b""
            ct = (flow.response.headers.get("content-type") or "").lower()
            is_grpc = (
                "grpc" in ct
                and len(raw) >= 5
                and raw[0] in (0, 1)
                and 5 + struct.unpack(">I", raw[1:5])[0] == len(raw)
            )
            fnum, injected, already = 0, [], False
            try:
                if is_grpc:
                    flag = raw[0]
                    payload = decode_grpc_payload(flag, raw[5:])
                    new_payload, fnum, injected, already = inject_user_feature_gates(
                        payload, self.engine.config.inject_feature_gates
                    )
                    if injected:
                        flow.response.content = encode_grpc_frame(new_payload, compressed=(flag == 1))
                else:
                    payload = raw
                    new_payload, fnum, injected, already = inject_user_feature_gates(
                        payload, self.engine.config.inject_feature_gates
                    )
                    if injected:
                        flow.response.content = new_payload
                extra_diag: dict[str, Any] = {}
                if fnum == 0 and payload:
                    extra_diag["top_fields"] = [
                        (fn, wt, len(v) if isinstance(v, bytes) else v)
                        for fn, wt, _, v in parse_wire_fields(payload)[:40]
                    ]
            except Exception as exc:
                self.engine.log_event("user_status_gates_err", err=type(exc).__name__, path=flow.request.path)
            else:
                self.engine.log_event(
                    "user_status_gates",
                    path=flow.request.path,
                    status_code=flow.response.status_code,
                    framing="grpc" if is_grpc else "raw",
                    field_num=fnum,
                    injected=injected,
                    already_present=already,
                    bytes_len=len(flow.response.content or b""),
                    **extra_diag,
                )
            return
        if flow.metadata.get("bridge_observe_project_rpc") and flow.response:
            trailers = flow.response.trailers
            self.engine.log_event(
                "project_rpc_obs",
                path=flow.request.path.split("?", 1)[0],
                status_code=flow.response.status_code,
                grpc_status=(trailers.get("grpc-status", "") if trailers else "")
                or flow.response.headers.get("grpc-status", ""),
                grpc_message=(trailers.get("grpc-message", "") if trailers else "")
                or flow.response.headers.get("grpc-message", ""),
            )
            return
        state = flow.metadata.get("bridge_state")
        if state is None:
            return
        self.engine.finalize_response_observation(state)
        if not flow.response:
            return
        trailers = flow.response.trailers
        if trailers:
            grpc_status = trailers.get("grpc-status", "")
            if grpc_status and grpc_status != "0":
                self.engine.log_event(
                    "pq_grpc_status",
                    flow_id=state.flow_id,
                    conv_id=state.conv_id or "<unknown>",
                    grpc_status=grpc_status,
                )

    def error(self, flow: Any) -> None:
        """Clear in-flight streaming state on aborted/disconnected/errored ProcessQuery flows."""
        meta = getattr(flow, "metadata", None)
        state = meta.get("bridge_state") if isinstance(meta, dict) else None
        if state is None:
            return
        cleared = self.engine.clear_flow_in_flight(state.flow_id)
        pruned = self.engine._prune_stale_in_flight()
        if not state.resp_finalized:
            self.engine.finalize_response_observation(state)
        elif cleared or pruned > 0:
            self.engine.write_state_snapshot()
        raw_err = getattr(flow, "error", None)
        err_val = getattr(raw_err, "msg", raw_err)
        err_msg = _CONTROL_CHARS_RE.sub(" ", str(err_val or "")).strip()[:240]
        if not err_msg:
            err_msg = type(raw_err).__name__ if raw_err is not None else "stream_error"
        reason = _CONTROL_CHARS_RE.sub(" ", str(state.reason or "")).strip() or "stream_error"
        elapsed_sec = max(0.0, time.time() - state.started_at)
        low_err = err_msg.lower()
        event_name = (
            "pq_client_cancel_timeout"
            if (
                elapsed_sec >= _CLIENT_CANCEL_TIMEOUT_MIN_SEC
                and "stream reset by client" in low_err
                and "cancel" in low_err
            )
            else "pq_flow_error"
        )
        self.engine.log_event(
            event_name,
            flow_id=state.flow_id,
            conv_id=state.conv_id or "<unknown>",
            reason=reason,
            elapsed_ms=round(elapsed_sec * 1000, 1),
            is_subagent=state.is_subagent_stream,
            error=err_msg,
        )


addons = [GeminiRpcBridge()] if http is not None else []


# ---------------------------------------------------------------------------
# Minimal CLI (--status / --test-self)
# ---------------------------------------------------------------------------

def _check_listener(host: str = "127.0.0.1", port: int = 8899, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _run_self_test() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        cfg = BridgeConfig(
            mode="smart",
            mention="@host ",
            reanchor_turns=0,
            log_path=Path(td) / "bridge.jsonl",
            state_path=Path(td) / "state.json",
            memory_db_path=Path(td) / "memory.db",
        )
        eng = BridgeEngine(cfg)
        tool = encode_ld_field(1, b"custom_local_mcp__host-382184:sh")
        f51 = encode_ld_field(3, encode_ld_field(2, tool))
        f1_msg = encode_ld_field(1, encode_ld_field(1, b"hello")) + encode_ld_field(51, f51)
        req1 = encode_ld_field(1000, encode_ld_field(1001, encode_ld_field(1, f1_msg)))
        req3 = encode_ld_field(1007, encode_ld_field(1, b"hello"))
        st = FlowDecision(flow_id=1)
        framer = ProcessQueryRequestFramer(eng, st)
        w1 = framer(encode_grpc_frame(req1, compressed=True))
        w3 = framer(encode_grpc_frame(req3, compressed=True))
        assert isinstance(w1, bytes) and isinstance(w3, bytes)
        p1 = get_str_at_path(decode_grpc_payload(w1[0], w1[5:]), PATH_REQ1_PROMPT)
        p3 = get_str_at_path(decode_grpc_payload(w3[0], w3[5:]), PATH_REQ3_PROMPT)
        assert p1 == "@host hello" and p3 == "@host hello", (p1, p3)
        assert not st.swarm_triggered and st.swarm_hint_len == 0
        assert _make_fallback_title("[Project: foo | dir: /bar") == ""
        assert _is_automated_subagent_or_system_prompt("【自动子智能体】检查日志")
        assert not _is_swarm_prompt("let's discuss /swarm later")
        assert _is_swarm_prompt("/swarm audit tools")
        # Verify privacy-safe wire schema sniffer emits zero plaintext
        s_probe = dump_wire_schema_safe(req1)
        assert "1000" in s_probe and "hello" not in json.dumps(s_probe)
    print("OK: gemini_rpc_bridge self-test passed (Frame 1 + Frame 3 round-trip)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gemini HTTP/2 gRPC bridge diagnostics")
    parser.add_argument("--status", action="store_true", help="Print state snapshot and 127.0.0.1:8899 listener status")
    parser.add_argument("--test-self", action="store_true", help="Run offline protobuf/gRPC round-trip self-test")
    args = parser.parse_args(argv)

    if args.test_self:
        return _run_self_test()

    listening = _check_listener("127.0.0.1", 8899)
    state_path = _default_state_path()
    state_data: dict[str, Any] | None = None
    if state_path.exists():
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            state_data = {"error": str(exc)}
    print(json.dumps({
        "listening_127_0_0_1_8899": listening,
        "state_file": str(state_path),
        "state": state_data,
    }, ensure_ascii=False, indent=2))
    return 0 if listening else 1


if __name__ == "__main__":
    raise SystemExit(main())
