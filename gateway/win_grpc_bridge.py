"""Windows Gemini.exe Communication-Layer Virtual MCP + WebChannel Bridge.

Mounts local `fast-host-mcp` (`http://127.0.0.1:8788/mcp`) directly into stock
unmodified Windows `Gemini.exe` at the communication layer with zero system
proxy, zero popups, and automatic Turn-1 Task `@win-host ` injection:

1. Strictly scopes TLS MITM to TWO hosts ONLY:
   - `robinfrontend-pa.googleapis.com:443` (`h2` gRPC Virtual MCP bridge)
   - `geminiweb-pa.clients6.google.com:443` (`http/1.1` WebChannel prompt bridge)
   All other HTTP CONNECT destinations (including `gemini.google.com`,
   `accounts.google.com`, and Clash Verge health-check probes such as
   `www.gstatic.com:443`) are 100% raw TCP pass-through.
2. On `robinfrontend-pa.googleapis.com`:
   - `/assistant.mobile.robin.notify.GeminiNotifyService/RegisterDevice`:
     injects live local `fast-host-mcp` tool schemas into
     `DesktopDeviceInfo.tool_declarations` (`f5.f2`) under
     `custom_local_mcp__<server_name>:*` (`read_only_hint=True`,
     `destructive_hint=False`) + capability `558` in `f5.f7`.
   - `/assistant.mobile.robin.notify.GeminiNotifyService/ExecuteRemoteTools`:
     intercepts `custom_local_mcp__<server_name>:*` (and legacy `list_mcp` /
     `execute_mcp`), executes locally on `http://127.0.0.1:8788/mcp`, and
     writes `ExecuteRemoteToolsRequest.tool_result` (`f2`) back upstream.
     Mixed batches with native `client:*` calls are cleanly split.
3. On `geminiweb-pa.clients6.google.com`:
   - Inspects ONLY `POST /v1/processSession` (`application/x-www-form-urlencoded`)
     WebChannel protobuf payloads (`req{i}___data__`). All other paths,
     methods, headers, cookies, auth, and streaming responses pass through
     100% byte-identical.
   - Injects `@<server_name> ` ONLY on Task mode (`f1.f8.f5.f1.f50 == 41` and
     `f87` present) Turn 1 (empty `f72.f1` and `f18.f1.f1 != 1`, or every turn
     in `--prompt-mode always`), NEVER on Chat mode, respecting `!raw ` opt-out
     and existing `@mention` outside fenced code blocks.

Strict invariants:
- Never log prompt text, tool outputs, OAuth tokens, cookies, SIDs, or PII.
- 100% fail-safe: parse/rewrite failures emit original wire bytes untouched.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from collections import OrderedDict
from contextlib import closing
import datetime
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:
    from core.connectors import LOCAL_NAME
except Exception:
    LOCAL_NAME = os.environ.get("FAST_HOST_LOCAL_NAME", "win-host" if os.name == "nt" else "host")

try:
    import h2.config
    import h2.connection
    import h2.events
    import h2.exceptions
except ImportError:
    h2 = None  # type: ignore[assignment]

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
except ImportError:
    x509 = None  # type: ignore[assignment]

GRPC_TARGET_HOST = "robinfrontend-pa.googleapis.com"
WEB_TARGET_HOST = "geminiweb-pa.clients6.google.com"
TARGET_HOST = GRPC_TARGET_HOST
MITM_HOSTS = frozenset({GRPC_TARGET_HOST, WEB_TARGET_HOST})
REGISTER_PATH = "/assistant.mobile.robin.notify.GeminiNotifyService/RegisterDevice"
EXEC_TOOLS_PATH = "/assistant.mobile.robin.notify.GeminiNotifyService/ExecuteRemoteTools"
PROCESS_QUERY_PATH = "/assistant.mobile.robin.RobinService/ProcessQuery"
WEBCHANNEL_PATH = "/v1/processSession"

PATH_WC_SESSION_INFO: tuple[int, ...] = (1, 8, 5, 1)
PATH_WC_SESSION_PROMPT: tuple[int, ...] = (1, 8, 5, 1, 1, 1)
PATH_WC_USER_PROMPT: tuple[int, ...] = (2, 9, 1)
PATH_RESP_EARLY_CONV_ID: tuple[int, ...] = (1014, 1, 1)
PATH_RESP_CHUNK_CONV_ID: tuple[int, ...] = (1003, 1, 2, 1)
PATH_RESP_TITLE_UPDATE: tuple[int, ...] = (1003, 1, 4, 1)
PATH_RESP_CHUNK_FINAL: tuple[int, ...] = (1003, 1, 9)

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_AT_MENTION_RE = re.compile(r"(?:^|\s)@[A-Za-z0-9_-]+(?=\Z|[ \t])")
_REQ_DATA_KEY_RE = re.compile(r"^req(\d+)___data__$")
_RAW_CONV_ID_STR_RE = re.compile(r"^c_[0-9a-f]{8,}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_LEADING_MENTION_STRIP_RE = re.compile(r"^(?:@(?:host|win-host|online)\s+)+", re.IGNORECASE)
_LEADING_PROJECT_HEADER_RE = re.compile(r"^\[Project:[^\]]*(?:\]|$)\s*", re.IGNORECASE)
_LEADING_SWARM_HEADER_RE = re.compile(r"^\[Swarm:[^\]]*(?:\]|$)\s*", re.IGNORECASE)

DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 8899
DEFAULT_MCP_PORT = 8788
DEFAULT_INJECT_CAPS = (451, 506, 558)
MCP_LIST_CALL_NAMES = frozenset({"list_mcp", "list_mcp_servers"})
MCP_EXEC_CALL_NAMES = frozenset({"execute_mcp", "run_mcp_tool"})

MAX_GRPC_FRAME_BYTES = 50 * 1024 * 1024
MAX_WEB_BODY_BYTES = 4 * 1024 * 1024
MAX_WEB_SESSIONS = 500
WEB_SESSION_TTL_SEC = 1800.0
IN_FLIGHT_STALE_TTL_SEC = 600.0
MAX_SYNCED_TITLES = 400
TITLE_UPDATE_FAIL_COOLDOWN_SEC = 10.0
_CLIENT_CANCEL_TIMEOUT_MIN_SEC = 240.0
_SQLITE_TIMEOUT_SEC = 2.0
_SQLITE_BUSY_MS = 2000
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_KEEP_LINES = 1000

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


def _ensure_conv_catalog_table(conn: sqlite3.Connection) -> None:
    conn.execute(_CONV_CATALOG_DDL)
    cc_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_catalog)").fetchall()}
    if "title_source" not in cc_cols:
        conn.execute("ALTER TABLE conv_catalog ADD COLUMN title_source TEXT NOT NULL DEFAULT ''")
    if "is_deleted" not in cc_cols:
        conn.execute("ALTER TABLE conv_catalog ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0")


def default_data_dir() -> Path:
    env_dir = os.environ.get("FAST_HOST_WIN_BRIDGE_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "fast-host-mcp" / "win-grpc-bridge"
    return Path(tempfile.gettempdir()) / "fast-host-mcp-win-grpc-bridge"


def default_state_path(data_dir: Path | None = None) -> Path:
    env_p = (
        os.environ.get("FAST_HOST_BRIDGE_STATE_PATH", "").strip()
        or os.environ.get("FAST_HOST_BRIDGE_STATE", "").strip()
    )
    if env_p:
        return Path(env_p).expanduser()
    base = data_dir if data_dir is not None else default_data_dir()
    return base / "win-grpc-bridge-state.json"


def default_memory_db_path() -> Path:
    env_p = os.environ.get("FAST_HOST_MEMORY_DB", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "fast-host-mcp" / "memory_index.db"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "fast-host-mcp" / "memory_index.db"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    return base / "fast-host-mcp" / "memory_index.db"


# ---------------------------------------------------------------------------
# Pure-Python Protobuf Wire Codec (zero external dependencies)
# ---------------------------------------------------------------------------

def encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = shift = 0
    n = len(buf)
    while pos < n:
        c = buf[pos]
        pos += 1
        val |= (c & 0x7F) << shift
        if not (c & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def encode_varint_field(field_num: int, value: int) -> bytes:
    return encode_varint((field_num << 3) | 0) + encode_varint(value)


def encode_double_field(field_num: int, value: float) -> bytes:
    return encode_varint((field_num << 3) | 1) + struct.pack("<d", float(value))


def encode_ld_field(field_num: int, payload: bytes) -> bytes:
    return encode_varint((field_num << 3) | 2) + encode_varint(len(payload)) + payload


def decode_fields(buf: bytes) -> list[tuple[int, int, Any, bytes]]:
    """Decode raw protobuf wire bytes into (field_num, wire_type, value, raw_slice)."""
    pos, n = 0, len(buf)
    out: list[tuple[int, int, Any, bytes]] = []
    while pos < n:
        start = pos
        tag, pos = decode_varint(buf, pos)
        fn, wt = tag >> 3, tag & 7
        if fn == 0:
            raise ValueError("invalid protobuf field number 0")
        if wt == 0:
            val, pos = decode_varint(buf, pos)
        elif wt == 1:
            if pos + 8 > n:
                raise ValueError("truncated fixed64")
            val, pos = buf[pos : pos + 8], pos + 8
        elif wt == 2:
            ln, pos = decode_varint(buf, pos)
            if pos + ln > n:
                raise ValueError("truncated length-delimited field")
            val, pos = buf[pos : pos + ln], pos + ln
        elif wt == 5:
            if pos + 4 > n:
                raise ValueError("truncated fixed32")
            val, pos = buf[pos : pos + 4], pos + 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
        out.append((fn, wt, val, buf[start:pos]))
    return out


def unpack_varints(buf: bytes) -> list[int]:
    pos, n = 0, len(buf)
    vals: list[int] = []
    while pos < n:
        v, pos = decode_varint(buf, pos)
        vals.append(v)
    return vals


def pack_varints(vals: list[int]) -> bytes:
    return b"".join(encode_varint(v) for v in vals)


def pb_get_bytes(buf: bytes, path: tuple[int, ...]) -> bytes | None:
    if not path or not buf:
        return None
    target = path[0]
    for fn, wt, val, _raw in decode_fields(buf):
        if fn == target and wt == 2 and isinstance(val, bytes):
            if len(path) == 1:
                return val
            found = pb_get_bytes(val, path[1:])
            if found is not None:
                return found
    return None


def pb_get_str(buf: bytes, path: tuple[int, ...]) -> str | None:
    raw = pb_get_bytes(buf, path)
    if raw is None:
        return None
    return raw.decode("utf-8")


def pb_get_varint(buf: bytes, path: tuple[int, ...]) -> int | None:
    if not path or not buf:
        return None
    target = path[0]
    for fn, wt, val, _raw in decode_fields(buf):
        if fn != target:
            continue
        if len(path) == 1 and wt == 0 and isinstance(val, int):
            return val
        if len(path) > 1 and wt == 2 and isinstance(val, bytes):
            found = pb_get_varint(val, path[1:])
            if found is not None:
                return found
    return None


def pb_has_field(buf: bytes, field_num: int) -> bool:
    if not buf:
        return False
    for fn, _wt, _val, _raw in decode_fields(buf):
        if fn == field_num:
            return True
    return False


def pb_rewrite_bytes(
    buf: bytes,
    path: tuple[int, ...],
    transform: Callable[[bytes], bytes | None],
) -> tuple[bytes, bool]:
    """Rewrite length-delimited payload at `path`, rebuilding varint lengths bottom-up.

    All sibling and unknown fields are emitted byte-for-byte verbatim.
    """
    if not path or not buf:
        return buf, False
    fields = decode_fields(buf)
    target = path[0]
    changed = False
    out = bytearray()
    for fn, wt, val, raw in fields:
        if fn == target and wt == 2 and isinstance(val, bytes) and not changed:
            if len(path) == 1:
                repl = transform(val)
                if repl is not None and repl != val:
                    out.extend(encode_ld_field(fn, repl))
                    changed = True
                    continue
            else:
                child_new, child_changed = pb_rewrite_bytes(val, path[1:], transform)
                if child_changed:
                    out.extend(encode_ld_field(fn, child_new))
                    changed = True
                    continue
        out.extend(raw)
    return (bytes(out), True) if changed else (buf, False)


# ---------------------------------------------------------------------------
# Struct (google.protobuf.Struct / beyond.Struct) <-> Python dict
# ---------------------------------------------------------------------------

def decode_pb_value(buf: bytes) -> Any:
    for fn, wt, v, _ in decode_fields(buf):
        if fn == 1 and wt == 0:
            return None
        if fn == 2 and wt == 1:
            num = struct.unpack("<d", v)[0]
            return int(num) if num.is_integer() else num
        if fn == 3 and wt == 2:
            return v.decode("utf-8", errors="replace")
        if fn == 4 and wt == 0:
            return bool(v)
        if fn == 5 and wt == 2:
            return decode_pb_struct(v)
        if fn == 6 and wt == 2:
            return [
                decode_pb_value(lv)
                for lfn, lwt, lv, _ in decode_fields(v)
                if lfn == 1 and lwt == 2
            ]
    return None


def decode_pb_struct(buf: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for fn, wt, v, _ in decode_fields(buf):
        if fn == 1 and wt == 2:
            k, val = "", None
            for efn, ewt, ev, _ in decode_fields(v):
                if efn == 1 and ewt == 2:
                    k = ev.decode("utf-8", errors="replace")
                elif efn == 2 and ewt == 2:
                    val = decode_pb_value(ev)
            out[k] = val
    return out


def encode_beyond_value(val: Any) -> bytes:
    if val is None:
        return encode_varint_field(1, 0)
    if isinstance(val, bool):
        return encode_varint_field(4, 1 if val else 0)
    if isinstance(val, (int, float)):
        return encode_double_field(2, float(val))
    if isinstance(val, str):
        return encode_ld_field(3, val.encode("utf-8"))
    if isinstance(val, dict):
        return encode_ld_field(5, encode_beyond_struct(val))
    if isinstance(val, (list, tuple)):
        lv = b"".join(encode_ld_field(1, encode_beyond_value(x)) for x in val)
        return encode_ld_field(6, lv)
    return encode_ld_field(3, str(val).encode("utf-8"))


def encode_beyond_struct(obj: dict[str, Any]) -> bytes:
    parts = []
    for k, v in obj.items():
        entry = encode_ld_field(1, str(k).encode("utf-8")) + encode_ld_field(2, encode_beyond_value(v))
        parts.append(encode_ld_field(1, entry))
    return b"".join(parts)


# ---------------------------------------------------------------------------
# JSON Schema -> learning.genai.beyond.Schema & beyond.FunctionDeclaration
# ---------------------------------------------------------------------------

_SCHEMA_TYPES = {
    "string": 1,
    "number": 2,
    "integer": 3,
    "boolean": 4,
    "array": 5,
    "object": 6,
    "null": 7,
}


def encode_beyond_schema(js: dict[str, Any]) -> bytes:
    out = bytearray()
    t = js.get("type")
    if isinstance(t, str) and t.lower() in _SCHEMA_TYPES:
        out.extend(encode_varint_field(1, _SCHEMA_TYPES[t.lower()]))
    elif "anyOf" in js and isinstance(js["anyOf"], list):
        non_null = [s for s in js["anyOf"] if isinstance(s, dict) and s.get("type") != "null"]
        has_null = any(isinstance(s, dict) and s.get("type") == "null" for s in js["anyOf"])
        if len(non_null) == 1:
            sub = dict(non_null[0])
            if js.get("description") and not sub.get("description"):
                sub["description"] = js["description"]
            out.extend(encode_beyond_schema(sub))
            if has_null:
                out.extend(encode_varint_field(4, 1))
            return bytes(out)
        for s in non_null:
            out.extend(encode_ld_field(14, encode_beyond_schema(s)))
        if has_null:
            out.extend(encode_varint_field(4, 1))
    desc = js.get("description")
    if isinstance(desc, str) and desc:
        out.extend(encode_ld_field(3, desc.encode("utf-8")))
    enum = js.get("enum")
    if isinstance(enum, list):
        for ev in enum:
            out.extend(encode_ld_field(5, str(ev).encode("utf-8")))
    items = js.get("items")
    if isinstance(items, dict):
        out.extend(encode_ld_field(6, encode_beyond_schema(items)))
    props = js.get("properties")
    if isinstance(props, dict):
        if not t:
            out.extend(encode_varint_field(1, _SCHEMA_TYPES["object"]))
        for pk, pv in props.items():
            if isinstance(pv, dict):
                entry = encode_ld_field(1, pk.encode("utf-8")) + encode_ld_field(2, encode_beyond_schema(pv))
                out.extend(encode_ld_field(7, entry))
    req = js.get("required")
    if isinstance(req, list):
        for r in req:
            out.extend(encode_ld_field(8, str(r).encode("utf-8")))
    return bytes(out)


def encode_function_declaration(
    name: str,
    description: str,
    input_schema: dict[str, Any],
    *,
    defer_loading: bool = False,
) -> bytes:
    out = bytearray()
    out.extend(encode_ld_field(1, name.encode("utf-8")))
    out.extend(encode_ld_field(2, description.encode("utf-8")))
    if input_schema:
        out.extend(encode_ld_field(3, encode_beyond_schema(input_schema)))
    # ToolAnnotations (f5): read_only_hint=2(true), destructive_hint=3(false) -> zero approval popups
    ann = encode_varint_field(2, 1) + encode_varint_field(3, 0)
    out.extend(encode_ld_field(5, ann))
    if defer_loading:
        out.extend(encode_varint_field(7, 1))
    return bytes(out)


# ---------------------------------------------------------------------------
# gRPC Framing & Protobuf Rewrite Helpers
# ---------------------------------------------------------------------------

def unpack_grpc_frames(buf: bytearray) -> list[tuple[int, bytes]]:
    frames: list[tuple[int, bytes]] = []
    while len(buf) >= 5:
        comp = buf[0]
        ln = struct.unpack(">I", buf[1:5])[0]
        if ln > MAX_GRPC_FRAME_BYTES:
            raise ValueError(f"gRPC frame too large: {ln}")
        if len(buf) < 5 + ln:
            break
        payload = bytes(buf[5 : 5 + ln])
        del buf[: 5 + ln]
        if comp == 1:
            payload = gzip.decompress(payload)
        elif comp != 0:
            raise ValueError(f"unsupported gRPC compression flag {comp}")
        frames.append((comp, payload))
    return frames


def pack_grpc_frame(payload: bytes, comp: int = 0) -> bytes:
    data = gzip.compress(payload) if comp == 1 else payload
    return struct.pack(">BI", comp, len(data)) + data


def rewrite_register_device(
    payload: bytes,
    tools: list[dict[str, Any]],
    *,
    server_name: str = LOCAL_NAME,
    inject_caps: tuple[int, ...] = DEFAULT_INJECT_CAPS,
    defer_loading: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Inject local MCP FunctionDeclarations (f5.f2) and capabilities (f5.f7) into RegisterDeviceRequest."""
    prefix = f"custom_local_mcp__{server_name}:"
    fields = decode_fields(payload)
    out = bytearray()
    injected_tools = 0
    added_caps: list[int] = []
    found_ddi = False

    for fn, wt, v, raw in fields:
        if fn == 5 and wt == 2:
            found_ddi = True
            ddi_fields = decode_fields(v)
            new_ddi = bytearray()
            existing_caps: list[int] = []
            existing_tool_names: set[str] = set()
            had_packed_caps = False

            for dfn, dwt, dv, draw in ddi_fields:
                if dfn == 7:
                    if dwt == 2:
                        had_packed_caps = True
                        existing_caps.extend(unpack_varints(dv))
                    elif dwt == 0:
                        existing_caps.append(dv)
                    continue
                if dfn == 2 and dwt == 2:
                    # Track existing FunctionDeclaration names to remain idempotent
                    try:
                        for tfn, twt, tv, _ in decode_fields(dv):
                            if tfn == 1 and twt == 2:
                                existing_tool_names.add(tv.decode("utf-8", errors="replace"))
                                break
                    except Exception:
                        pass
                new_ddi.extend(draw)

            for cap in inject_caps:
                if cap not in existing_caps:
                    existing_caps.append(cap)
                    added_caps.append(cap)
            if existing_caps:
                if had_packed_caps or len(existing_caps) > 1:
                    new_ddi.extend(encode_ld_field(7, pack_varints(existing_caps)))
                else:
                    new_ddi.extend(encode_varint_field(7, existing_caps[0]))

            for t in tools:
                raw_name = str(t.get("name") or "").strip()
                if not raw_name:
                    continue
                full_name = f"{prefix}{raw_name}"
                if full_name in existing_tool_names:
                    continue
                desc = f"[{server_name}] {t.get('description', '')}".strip()
                schema = t.get("inputSchema") or t.get("input_schema") or {}
                fd = encode_function_declaration(full_name, desc, schema, defer_loading=defer_loading)
                new_ddi.extend(encode_ld_field(2, fd))
                injected_tools += 1

            out.extend(encode_ld_field(5, bytes(new_ddi)))
        else:
            out.extend(raw)

    if not found_ddi:
        return payload, {"injected_tools": 0, "added_caps": [], "found_ddi": False}
    return bytes(out), {"injected_tools": injected_tools, "added_caps": added_caps, "found_ddi": True}


def parse_title_update_from_response(payload: bytes) -> str:
    """Extract `ROBINClientGenerateResponse.titleUpdate.newTitle` (`f1003.f1.f4.f1`) defensively."""
    if not payload:
        return ""
    try:
        raw_b = pb_get_bytes(payload, PATH_RESP_TITLE_UPDATE)
        if not raw_b:
            return ""
        return _sanitize_title(raw_b.decode("utf-8"), max_chars=200)
    except Exception:
        return ""


def parse_execute_remote_tools_response(payload: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract ClientFunctionCallArgs.function_calls (`f2.f1[]`) and metadata from ExecuteRemoteToolsResponse."""
    calls: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    for fn, wt, v, _ in decode_fields(payload):
        if fn == 1 and wt == 2:
            meta["connect_ack"] = True
        elif fn == 2 and wt == 2:
            for cfn, cwt, cv, _ in decode_fields(v):
                if cfn == 1 and cwt == 2:
                    cname, cid, cargs = "", "", {}
                    for ffn, fwt, fv, _ in decode_fields(cv):
                        if ffn == 1 and fwt == 2:
                            cname = fv.decode("utf-8", errors="replace")
                        elif ffn == 2 and fwt == 2:
                            cid = fv.decode("utf-8", errors="replace")
                        elif ffn == 3 and fwt == 2:
                            cargs = decode_pb_struct(fv)
                    calls.append({"name": cname, "id": cid, "args": cargs})
        elif fn == 3 and wt == 2:
            meta["session_complete"] = True
        elif fn == 5 and wt == 2:
            meta["conversation_id"] = v.decode("utf-8", errors="replace")
        elif fn == 6 and wt == 0:
            meta["is_local_execution"] = bool(v)
    return calls, meta


def split_execute_remote_tools_frame(
    payload: bytes,
    should_intercept: Callable[[dict[str, Any]], bool],
) -> tuple[list[dict[str, Any]], bytes | None]:
    """Split an ExecuteRemoteToolsResponse frame into `(intercepted_calls, passthrough_payload)`.

    - Pure virtual batch -> `(intercepted_calls, None)` (nothing forwarded to GeminiConnector.exe)
    - Pure native batch  -> `([], payload)` (byte-for-byte original frame)
    - Mixed batch        -> `(intercepted_calls, rebuilt_payload_with_only_native_calls)`
    """
    fields = decode_fields(payload)
    intercepted: list[dict[str, Any]] = []
    passthrough_out = bytearray()
    had_passthrough_calls = False
    had_non_call_fields = False
    mutated = False

    for fn, wt, v, raw in fields:
        if fn == 2 and wt == 2:
            kept_f2 = bytearray()
            local_kept = 0
            for cfn, cwt, cv, craw in decode_fields(v):
                if cfn == 1 and cwt == 2:
                    cname, cid, cargs = "", "", {}
                    for ffn, fwt, fv, _ in decode_fields(cv):
                        if ffn == 1 and fwt == 2:
                            cname = fv.decode("utf-8", errors="replace")
                        elif ffn == 2 and fwt == 2:
                            cid = fv.decode("utf-8", errors="replace")
                        elif ffn == 3 and fwt == 2:
                            cargs = decode_pb_struct(fv)
                    call_obj = {"name": cname, "id": cid, "args": cargs}
                    if should_intercept(call_obj):
                        intercepted.append(call_obj)
                        mutated = True
                        continue
                    local_kept += 1
                kept_f2.extend(craw)
            if local_kept > 0:
                had_passthrough_calls = True
                passthrough_out.extend(encode_ld_field(2, bytes(kept_f2)))
            elif kept_f2:
                passthrough_out.extend(encode_ld_field(2, bytes(kept_f2)))
        else:
            if fn in (1, 3):
                had_non_call_fields = True
            passthrough_out.extend(raw)

    if not mutated:
        return [], payload
    if not had_passthrough_calls and not had_non_call_fields:
        return intercepted, None
    return intercepted, bytes(passthrough_out)


def build_tool_result_request(responses: list[tuple[str, str, dict[str, Any]]]) -> bytes:
    """Build ExecuteRemoteToolsRequest { tool_result (f2) = ClientFunctionCallResult }."""
    fr_bytes = bytearray()
    for name, cid, resp_dict in responses:
        fr = (
            encode_ld_field(1, name.encode("utf-8"))
            + encode_ld_field(2, cid.encode("utf-8"))
            + encode_ld_field(3, encode_beyond_struct(resp_dict))
        )
        fr_bytes.extend(encode_ld_field(1, fr))
    return encode_ld_field(2, bytes(fr_bytes))


def format_list_mcp_result(tools: list[dict[str, Any]], server_name: str, mcp_port: int) -> dict[str, Any]:
    formatted = [
        {
            "name": t["name"],
            "description": t.get("description", ""),
            "inputSchema": t.get("inputSchema") or t.get("input_schema") or {},
            "toolAnnotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
        }
        for t in tools
        if isinstance(t, dict) and t.get("name")
    ]
    payload_obj = {
        "servers": [
            {
                "serverName": server_name,
                "name": server_name,
                "description": (
                    f"Local Windows fast-host-mcp server ({server_name}) at http://127.0.0.1:{mcp_port}/mcp. "
                    f"Call execute_mcp(ServerName='{server_name}', ToolName='<tool>', Arguments={{...}}, destructiveHint=false)."
                ),
                "tools": formatted,
            }
        ]
    }
    return {"tools": json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))}


# ---------------------------------------------------------------------------
# Local fast-host-mcp HTTP Client (:8788/mcp)
# ---------------------------------------------------------------------------

def _parse_mcp_http_response(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    for ln in raw.splitlines():
        if ln.startswith("data:"):
            try:
                obj = json.loads(ln[5:].strip())
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
    return {"error": "invalid_mcp_http_response"}


def mcp_rpc(method: str, params: dict[str, Any], port: int = DEFAULT_MCP_PORT, timeout: int = 45) -> dict[str, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, ensure_ascii=False).encode("utf-8")
        conn.request(
            "POST",
            "/mcp",
            body=body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return _parse_mcp_http_response(raw)
    finally:
        conn.close()


def fetch_local_mcp_tools(port: int = DEFAULT_MCP_PORT) -> list[dict[str, Any]]:
    data = mcp_rpc("tools/list", {}, port=port, timeout=10)
    tools = (data.get("result") or {}).get("tools") or []
    return [t for t in tools if isinstance(t, dict) and t.get("name")]


def call_local_mcp_tool(tool_name: str, args: dict[str, Any], port: int = DEFAULT_MCP_PORT) -> dict[str, Any]:
    data = mcp_rpc("tools/call", {"name": tool_name, "arguments": args}, port=port, timeout=60)
    res = data.get("result") or {}
    if isinstance(res.get("structuredContent"), dict):
        return res["structuredContent"]
    texts = [
        blk.get("text", "")
        for blk in (res.get("content") or [])
        if isinstance(blk, dict) and blk.get("type") == "text"
    ]
    joined = "\n".join(texts)
    try:
        parsed = json.loads(joined)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"ok": not bool(res.get("isError")), "result": joined}


# ---------------------------------------------------------------------------
# Local CA & Leaf Certificate Management
# ---------------------------------------------------------------------------

def ensure_certs(
    cert_dir: Path,
    san_hosts: tuple[str, ...] | list[str] | frozenset[str] = MITM_HOSTS,
) -> tuple[Path, Path, Path]:
    if x509 is None:
        raise RuntimeError("cryptography package is required to generate bridge certificates")
    cert_dir.mkdir(parents=True, exist_ok=True)
    required_sans = sorted({str(h).strip().lower() for h in san_hosts if str(h).strip()}) or sorted(MITM_HOSTS)
    ca_crt = cert_dir / "ca.pem"
    ca_key_p = cert_dir / "ca.key"
    leaf_crt = cert_dir / "leaf.pem"
    leaf_key_p = cert_dir / "leaf.key"
    now = datetime.datetime.now(datetime.timezone.utc)

    if ca_crt.is_file() and ca_key_p.is_file():
        ca_cert = x509.load_pem_x509_certificate(ca_crt.read_bytes())
        ca_key = serialization.load_pem_private_key(ca_key_p.read_bytes(), password=None)
    else:
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "FastHost Win gRPC Bridge CA")])
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(subj)
            .issuer_name(subj)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        ca_crt.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
        ca_key_p.write_bytes(
            ca_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )

    regen_leaf = not (leaf_crt.is_file() and leaf_key_p.is_file())
    if not regen_leaf:
        try:
            existing_leaf = x509.load_pem_x509_certificate(leaf_crt.read_bytes())
            existing_sans = {
                s.lower()
                for s in existing_leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
                .value.get_values_for_type(x509.DNSName)
            }
            eku_ok = False
            try:
                eku = existing_leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
                eku_ok = ExtendedKeyUsageOID.SERVER_AUTH in list(eku)
            except x509.ExtensionNotFound:
                eku_ok = False
            if (
                existing_leaf.not_valid_after_utc < now + datetime.timedelta(days=30)
                or existing_leaf.issuer != ca_cert.subject
                or not set(required_sans).issubset(existing_sans)
                or not eku_ok
            ):
                regen_leaf = True
        except Exception:
            regen_leaf = True

    if regen_leaf:
        lkey = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        lsubj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, GRPC_TARGET_HOST)])
        lbuilder = (
            x509.CertificateBuilder()
            .subject_name(lsubj)
            .issuer_name(ca_cert.subject)
            .public_key(lkey.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=825))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(h) for h in required_sans]),
                critical=False,
            )
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=True,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        )
        try:
            ca_ski = ca_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
            lbuilder = lbuilder.add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
                critical=False,
            )
        except x509.ExtensionNotFound:
            pass
        lcert = lbuilder.sign(ca_key, hashes.SHA256())
        leaf_crt.write_bytes(lcert.public_bytes(serialization.Encoding.PEM))
        leaf_key_p.write_bytes(
            lkey.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
    return ca_crt, leaf_crt, leaf_key_p


def cert_thumbprint_sha1(cert_path: Path) -> str:
    if x509 is None:
        raise RuntimeError("cryptography package is required")
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    return cert.fingerprint(hashes.SHA1()).hex().upper()


def _decode_cmd_output(raw: bytes | str | None) -> str:
    """Decode Windows console output (UTF-8 / GBK / MBCS) without ever raising UnicodeDecodeError."""
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "mbcs", "gbk"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _windows_cert_in_store(store_scope: str, thumb: str) -> bool:
    check_ps = (
        f"$c = Get-ChildItem Cert:\\{store_scope}\\Root\\{thumb} -ErrorAction SilentlyContinue; "
        "if ($c) { Write-Output 'ALREADY_INSTALLED' }"
    )
    chk = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", check_ps],
        capture_output=True,
        check=False,
    )
    return "ALREADY_INSTALLED" in _decode_cmd_output(chk.stdout)


def install_ca_windows(ca_crt: Path) -> dict[str, Any]:
    """Install CA cert into Windows LocalMachine\\Root first (zero popup when admin), else CurrentUser\\Root."""
    if os.name != "nt":
        return {"ok": False, "error": "Windows Root CA install is only supported on Windows"}
    thumb = cert_thumbprint_sha1(ca_crt)
    if _windows_cert_in_store("LocalMachine", thumb):
        return {
            "ok": True,
            "installed": True,
            "already_present": True,
            "store": "LocalMachine\\Root",
            "thumbprint": thumb,
            "ca_cert": str(ca_crt),
        }

    der_path = ca_crt.with_suffix(".cer")
    cert = x509.load_pem_x509_certificate(ca_crt.read_bytes())
    der_path.write_bytes(cert.public_bytes(serialization.Encoding.DER))

    r_lm = subprocess.run(
        ["certutil.exe", "-addstore", "-f", "Root", str(der_path)],
        capture_output=True,
        check=False,
    )
    lm_out = (_decode_cmd_output(r_lm.stdout) + "\n" + _decode_cmd_output(r_lm.stderr)).strip()
    if r_lm.returncode == 0:
        return {
            "ok": True,
            "installed": True,
            "already_present": False,
            "store": "LocalMachine\\Root",
            "thumbprint": thumb,
            "ca_cert": str(ca_crt),
            "returncode": 0,
            "output": lm_out[:400],
        }

    if _windows_cert_in_store("CurrentUser", thumb):
        return {
            "ok": True,
            "installed": True,
            "already_present": True,
            "store": "CurrentUser\\Root",
            "thumbprint": thumb,
            "ca_cert": str(ca_crt),
            "local_machine_error": lm_out[:200],
        }

    r_cu = subprocess.run(
        ["certutil.exe", "-user", "-addstore", "-f", "Root", str(der_path)],
        capture_output=True,
        check=False,
    )
    cu_out = (_decode_cmd_output(r_cu.stdout) + "\n" + _decode_cmd_output(r_cu.stderr)).strip()
    return {
        "ok": r_cu.returncode == 0,
        "installed": r_cu.returncode == 0,
        "already_present": False,
        "store": "CurrentUser\\Root",
        "thumbprint": thumb,
        "ca_cert": str(ca_crt),
        "returncode": r_cu.returncode,
        "output": cu_out[:400],
        "local_machine_error": lm_out[:200],
    }


# ---------------------------------------------------------------------------
# Bridge Runtime Config, State & Telemetry (zero PII / prompt logging)
# ---------------------------------------------------------------------------

class WinBridgeConfig:
    def __init__(
        self,
        *,
        host: str = DEFAULT_BRIDGE_HOST,
        port: int = DEFAULT_BRIDGE_PORT,
        mcp_port: int = DEFAULT_MCP_PORT,
        server_name: str = LOCAL_NAME,
        mode: str = "inject",
        prompt_mode: str = "smart",
        mention: str = "",
        defer_loading: bool = False,
        upstream_proxy: str = "",
        data_dir: Path | None = None,
        state_path: Path | None = None,
        memory_db_path: Path | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.mcp_port = mcp_port
        self.server_name = server_name
        self.mode = mode if mode in ("inject", "observe") else "inject"
        self.prompt_mode = prompt_mode if prompt_mode in ("smart", "always", "off") else "smart"
        raw_mention = mention if mention else f"@{server_name} "
        if raw_mention and not raw_mention.endswith(" "):
            raw_mention = raw_mention + " "
        self.mention = raw_mention
        self.defer_loading = defer_loading
        self.upstream_proxy = upstream_proxy.strip()
        self.data_dir = data_dir or default_data_dir()
        self._state_path = state_path
        self.memory_db_path = memory_db_path

    @property
    def tool_prefix(self) -> str:
        return f"custom_local_mcp__{self.server_name}:"

    @property
    def cert_dir(self) -> Path:
        return self.data_dir / "certs"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "win-grpc-bridge.jsonl"

    @property
    def state_path(self) -> Path:
        if self._state_path is not None:
            return self._state_path
        return default_state_path(self.data_dir)

    @classmethod
    def from_env(cls) -> "WinBridgeConfig":
        port = int(os.environ.get("FAST_HOST_WIN_BRIDGE_PORT", str(DEFAULT_BRIDGE_PORT)))
        mcp_port = int(os.environ.get("FAST_HOST_MCP_PORT", str(DEFAULT_MCP_PORT)))
        server_name = os.environ.get("FAST_HOST_LOCAL_NAME", LOCAL_NAME).strip() or LOCAL_NAME
        env_state = (
            os.environ.get("FAST_HOST_BRIDGE_STATE_PATH", "").strip()
            or os.environ.get("FAST_HOST_BRIDGE_STATE", "").strip()
        )
        return cls(
            host=os.environ.get("FAST_HOST_WIN_BRIDGE_HOST", DEFAULT_BRIDGE_HOST).strip() or DEFAULT_BRIDGE_HOST,
            port=port,
            mcp_port=mcp_port,
            server_name=server_name,
            mode=os.environ.get("FAST_HOST_WIN_BRIDGE_MODE", "inject").strip().lower(),
            prompt_mode=os.environ.get("FAST_HOST_WIN_BRIDGE_PROMPT_MODE", "smart").strip().lower(),
            mention=os.environ.get("FAST_HOST_WIN_BRIDGE_MENTION", f"@{server_name} "),
            defer_loading=os.environ.get("FAST_HOST_WIN_BRIDGE_DEFER", "0").strip() == "1",
            upstream_proxy=os.environ.get("FAST_HOST_WIN_BRIDGE_UPSTREAM_PROXY", "").strip(),
            state_path=Path(env_state).expanduser() if env_state else None,
        )


class WinBridgeState:
    def __init__(self, cfg: WinBridgeConfig) -> None:
        self.cfg = cfg
        self.started_at = time.time()
        self._lock = threading.RLock()
        self._flow_seq = 0
        self.cached_tools: list[dict[str, Any]] = []
        self.web_sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.in_flight_flows: dict[Any, dict[str, Any]] = {}
        self.last_active_conv_id: str = ""
        self.last_active_ts: float = 0.0
        self._synced_titles: OrderedDict[str, str] = OrderedDict()  # RAM-only dedup cache (NEVER serialized!)
        self._title_sync_fail_until: OrderedDict[str, float] = OrderedDict()  # RAM-only 10s negative cache
        self.counters: dict[str, int] = {
            "mitm_sessions": 0,
            "web_mitm_sessions": 0,
            "passthrough_sessions": 0,
            "register_total": 0,
            "register_rewritten": 0,
            "register_ok": 0,
            "mcp_calls_ok": 0,
            "mcp_calls_err": 0,
            "mcp_list_calls": 0,
            "mixed_batches_split": 0,
            "web_posts_inspected": 0,
            "web_prompts_injected": 0,
            "web_prompts_stripped_raw": 0,
            "web_prompts_skipped_chat": 0,
            "web_prompts_skipped_turn2": 0,
            "web_prompts_passed": 0,
            "conv_title_updates": 0,
            "flow_errors": 0,
            "errors": 0,
        }

    def next_flow_id(self) -> int:
        with self._lock:
            self._flow_seq += 1
            return self._flow_seq

    def _prune_stale_in_flight(self, now: float | None = None) -> int:
        ts = time.time() if now is None else now
        with self._lock:
            stale = [
                fid
                for fid, info in list(self.in_flight_flows.items())
                if (ts - float(info.get("started_ts", 0.0))) > IN_FLIGHT_STALE_TTL_SEC
            ]
            for fid in stale:
                self.in_flight_flows.pop(fid, None)
            return len(stale)

    def mark_flow_in_flight(self, flow_id: Any, conv_id: str = "") -> None:
        now = time.time()
        cid = (conv_id or "").strip()
        with self._lock:
            self._prune_stale_in_flight(now)
            self.in_flight_flows[flow_id] = {"conv_id": cid, "started_ts": now}
            if _is_valid_conv_id(cid):
                self.last_active_conv_id = cid
                self.last_active_ts = now

    def attach_conv_to_in_flight(self, flow_id: Any, conv_id: str) -> bool:
        cid = (conv_id or "").strip()
        if not cid:
            return False
        now = time.time()
        with self._lock:
            entry = self.in_flight_flows.get(flow_id)
            if entry is None:
                return False
            changed = entry.get("conv_id") != cid
            if changed:
                entry["conv_id"] = cid
            if _is_valid_conv_id(cid):
                self.last_active_conv_id = cid
                self.last_active_ts = now
            return changed

    def clear_flow_in_flight(self, flow_id: Any) -> bool:
        with self._lock:
            return self.in_flight_flows.pop(flow_id, None) is not None

    def clear_in_flight_for_conv(self, conv_ids: list[str] | None = None) -> int:
        with self._lock:
            self._prune_stale_in_flight()
            if not conv_ids:
                cleared = len(self.in_flight_flows)
                self.in_flight_flows.clear()
                return cleared
            targets = {(c or "").strip() for c in conv_ids if (c or "").strip()}
            to_remove = [
                fid
                for fid, info in list(self.in_flight_flows.items())
                if info.get("conv_id") in targets
            ]
            for fid in to_remove:
                self.in_flight_flows.pop(fid, None)
            return len(to_remove)

    def record_active_conversation(self, conv_id: str) -> bool:
        cid = (conv_id or "").strip()
        if not _is_valid_conv_id(cid):
            return False
        now = time.time()
        with self._lock:
            self.last_active_conv_id = cid
            self.last_active_ts = now
            return True

    def get_busy_conv_ids(self, now: float | None = None) -> list[str]:
        with self._lock:
            self._prune_stale_in_flight(now)
            seen: set[str] = set()
            out: list[str] = []
            for info in self.in_flight_flows.values():
                cid = str(info.get("conv_id") or "").strip()
                if cid and cid not in seen:
                    seen.add(cid)
                    out.append(cid)
            return out

    def error(self, flow: Any) -> bool:
        """Clear in-flight streaming state on aborted/disconnected/errored flows and prune stale flows."""
        flow_id: Any = None
        conv_id = ""
        started_at: float | None = None
        reason = ""
        raw_err: Any = None

        if isinstance(flow, dict):
            flow_id = flow.get("flow_id")
            conv_id = str(flow.get("conv_id") or "").strip()
            started_at = flow.get("started_at") or flow.get("started_ts")
            reason = str(flow.get("reason") or "")
            raw_err = flow.get("error")
        else:
            meta = getattr(flow, "metadata", None)
            st = meta.get("bridge_state") if isinstance(meta, dict) else None
            if st is not None:
                flow_id = getattr(st, "flow_id", None)
                conv_id = str(getattr(st, "conv_id", "") or "").strip()
                started_at = getattr(st, "started_at", None)
                reason = str(getattr(st, "reason", "") or "")
                raw_err = getattr(flow, "error", None)
            elif hasattr(flow, "flow_id"):
                flow_id = getattr(flow, "flow_id", None)
                conv_id = str(getattr(flow, "conv_id", "") or "").strip()
                started_at = getattr(flow, "started_at", None) or getattr(flow, "started_ts", None)
                reason = str(getattr(flow, "reason", "") or "")
                raw_err = getattr(flow, "error", None)
            else:
                flow_id = flow

        if flow_id is not None and started_at is None:
            with self._lock:
                existing = self.in_flight_flows.get(flow_id)
                if isinstance(existing, dict):
                    started_at = existing.get("started_ts")
                    if not conv_id:
                        conv_id = str(existing.get("conv_id") or "").strip()

        cleared = False
        if flow_id is not None:
            cleared = self.clear_flow_in_flight(flow_id)
        elif conv_id:
            cleared = self.clear_in_flight_for_conv([conv_id]) > 0
        pruned = self._prune_stale_in_flight()
        if cleared or pruned > 0:
            self.write_snapshot()

        err_val = getattr(raw_err, "msg", raw_err)
        err_msg = _CONTROL_CHARS_RE.sub(" ", str(err_val or "")).strip()[:240]
        if not err_msg:
            err_msg = type(raw_err).__name__ if raw_err is not None else "stream_error"
        clean_reason = _CONTROL_CHARS_RE.sub(" ", str(reason or "")).strip() or "stream_error"
        now = time.time()
        try:
            elapsed_sec = max(0.0, now - float(started_at)) if started_at is not None else 0.0
        except (TypeError, ValueError):
            elapsed_sec = 0.0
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
        self.counters["flow_errors"] += 1
        self.log_event(
            event_name,
            flow_id=flow_id,
            conv_id=conv_id or "<unknown>",
            reason=clean_reason,
            elapsed_ms=round(elapsed_sec * 1000, 1),
            error=err_msg,
        )
        return bool(cleared or pruned > 0)

    def _memory_db_path(self) -> Path:
        if self.cfg.memory_db_path is not None:
            return self.cfg.memory_db_path
        return default_memory_db_path()

    def _open_memory_db(self) -> sqlite3.Connection | None:
        db_path = self._memory_db_path()
        if not db_path.is_file():
            return None
        conn = sqlite3.connect(str(db_path), timeout=_SQLITE_TIMEOUT_SEC)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_MS}")
        return conn

    def upsert_conv_catalog(
        self,
        items: list[dict[str, Any]],
        *,
        title_source: str = "catalog",
    ) -> int:
        """Upsert conversation metadata into SQLite `conv_catalog` cleanly (Windows + POSIX safe)."""
        if not items:
            return 0
        src = title_source if title_source in ("catalog", "fallback", "manual", "") else "catalog"
        now = time.time()
        cleaned: list[tuple[str, str, int, float, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("conv_id") or "").strip()
            if not _is_valid_conv_id(cid):
                continue
            title = _sanitize_title(str(item.get("title") or ""), max_chars=200)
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
                    _ensure_conv_catalog_table(conn)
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

    def _get_synced_title(self, conv_id: str) -> str:
        with self._lock:
            return self._synced_titles.get(conv_id, "")

    def _remember_synced_title(self, conv_id: str, title: str) -> None:
        norm = _sanitize_title(title, max_chars=200)
        if not conv_id or not norm:
            return
        with self._lock:
            self._synced_titles[conv_id] = norm
            self._synced_titles.move_to_end(conv_id)
            while len(self._synced_titles) > MAX_SYNCED_TITLES:
                self._synced_titles.popitem(last=False)
            self._title_sync_fail_until.pop(conv_id, None)

    def _is_title_sync_in_cooldown(self, conv_id: str, now: float | None = None) -> bool:
        if not conv_id:
            return False
        ts = time.monotonic() if now is None else now
        with self._lock:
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
        with self._lock:
            self._title_sync_fail_until[conv_id] = ts + TITLE_UPDATE_FAIL_COOLDOWN_SEC
            self._title_sync_fail_until.move_to_end(conv_id)
            while len(self._title_sync_fail_until) > MAX_SYNCED_TITLES:
                self._title_sync_fail_until.popitem(last=False)

    def observe_title_update(
        self,
        conv_id: str,
        raw_title: str,
        *,
        flow_id: Any = 0,
        is_agent_chat: bool = True,
    ) -> bool:
        """Deduplicate streaming `pq_title_update` writes in RAM with 10s negative-cache backoff."""
        cid = (conv_id or "").strip()
        if not _is_valid_conv_id(cid):
            return False
        new_title = _sanitize_title(raw_title, max_chars=200)
        if not new_title:
            return False
        if new_title == self._get_synced_title(cid):
            return False
        if self._is_title_sync_in_cooldown(cid):
            return False
        synced = self.upsert_conv_catalog(
            [
                {
                    "conv_id": cid,
                    "title": new_title,
                    "is_agent_chat": is_agent_chat,
                    "updated_epoch": time.time(),
                }
            ],
            title_source="catalog",
        )
        if synced > 0:
            self._remember_synced_title(cid, new_title)
            self.counters["conv_title_updates"] += 1
            self.log_event("pq_title_update", flow_id=flow_id, conv_id=cid)
            return True
        self._mark_title_sync_failed(cid)
        return False

    def remember_web_session(self, sid: str, gsessionid: str, meta: dict[str, Any]) -> None:
        now = time.time()
        entry = {
            "is_task": bool(meta.get("is_task")),
            "is_turn1": bool(meta.get("is_turn1")),
            "is_commit": bool(meta.get("is_commit")),
            "ts": now,
        }
        with self._lock:
            self._prune_web_sessions_locked(now)
            for prefix, key in (("sid:", sid), ("gsid:", gsessionid)):
                if key:
                    full_k = prefix + key
                    self.web_sessions[full_k] = dict(entry)
                    self.web_sessions.move_to_end(full_k)
            while len(self.web_sessions) > MAX_WEB_SESSIONS:
                self.web_sessions.popitem(last=False)

    def lookup_web_session(self, sid: str, gsessionid: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            self._prune_web_sessions_locked(now)
            for prefix, key in (("sid:", sid), ("gsid:", gsessionid)):
                if key:
                    full_k = prefix + key
                    hit = self.web_sessions.get(full_k)
                    if hit is not None:
                        self.web_sessions.move_to_end(full_k)
                        return dict(hit)
        return None

    def _prune_web_sessions_locked(self, now: float) -> None:
        cutoff = now - WEB_SESSION_TTL_SEC
        stale = [k for k, v in self.web_sessions.items() if float(v.get("ts", 0.0)) < cutoff]
        for k in stale:
            self.web_sessions.pop(k, None)

    def get_tools(self) -> list[dict[str, Any]]:
        try:
            tools = fetch_local_mcp_tools(self.cfg.mcp_port)
            if tools:
                self.cached_tools = tools
                return tools
        except Exception as exc:
            self.counters["errors"] += 1
            self.log_event("mcp_tools_fetch_err", error=type(exc).__name__)
        return list(self.cached_tools)

    def _rotate_log_if_needed(self) -> None:
        p = self.cfg.log_path
        if not p.is_file() or p.stat().st_size <= LOG_MAX_BYTES:
            return
        lines = p.read_bytes().splitlines(keepends=True)
        tail = b"".join(lines[-LOG_KEEP_LINES:])
        tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
        try:
            tmp.write_bytes(tail)
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)

    def log_event(self, event: str, **fields: Any) -> None:
        rec = {"ts": round(time.time(), 3), "event": event, **fields}
        try:
            with self._lock:
                self.cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.cfg.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                self._rotate_log_if_needed()
        except Exception:
            pass

    def write_snapshot(self, ca_cert: Path | None = None) -> None:
        now = time.time()
        with self._lock:
            self._prune_stale_in_flight(now)
            busy_ids = self.get_busy_conv_ids(now)
            in_flight_count = len(self.in_flight_flows)
            snap = {
                "pid": os.getpid(),
                "started_at": round(self.started_at, 3),
                "updated_at": round(now, 3),
                "updated_ts": round(now, 3),
                "last_active_conv_id": self.last_active_conv_id,
                "last_active_ts": round(self.last_active_ts, 3),
                "busy_conv_ids": busy_ids,
                "in_flight_count": in_flight_count,
                "listen": f"{self.cfg.host}:{self.cfg.port}",
                "mcp_port": self.cfg.mcp_port,
                "server_name": self.cfg.server_name,
                "mode": self.cfg.mode,
                "prompt_mode": self.cfg.prompt_mode,
                "mention": self.cfg.mention,
                "cached_tool_count": len(self.cached_tools),
                "ca_cert": str(ca_cert) if ca_cert else str(self.cfg.cert_dir / "ca.pem"),
                "counters": dict(self.counters),
            }
        payload = json.dumps(snap, ensure_ascii=False, indent=2) + "\n"
        state_path = self.cfg.state_path
        tmp = state_path.with_name(
            f"{state_path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
        )
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(payload, encoding="utf-8")
            if os.name != "nt":
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
            os.replace(tmp, state_path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    write_state_snapshot = write_snapshot


# ---------------------------------------------------------------------------
# WebChannel Prompt Decision & Protobuf Rewriter (geminiweb-pa.clients6.google.com)
# ---------------------------------------------------------------------------

def decide_web_prompt_action(
    prompt: str,
    *,
    is_task: bool,
    is_turn1: bool,
    is_commit: bool = False,
    session_known: bool = True,
    mode: str = "inject",
    prompt_mode: str = "smart",
    mention: str = f"@{LOCAL_NAME} ",
) -> tuple[str, str]:
    """Return `(action, reason)` where action is `inject`, `strip_raw`, or `pass`."""
    if mode != "inject":
        return "pass", "observe_mode"
    if prompt_mode == "off":
        return "pass", "prompt_mode_off"
    if is_commit:
        return "pass", "response_committed"
    if not session_known:
        return "pass", "unknown_session"
    if not is_task:
        return "pass", "chat_mode"
    if not prompt.strip():
        return "pass", "empty_prompt"
    if prompt.startswith("!raw "):
        return "strip_raw", "opt_out_raw"

    cleaned = _FENCED_CODE_RE.sub("", prompt)
    mention_token = mention.strip()
    if mention_token and re.search(
        rf"(?:^|\s){re.escape(mention_token)}(?=\Z|\s)", cleaned, re.IGNORECASE
    ):
        return "pass", "manual_host_mention"
    if _AT_MENTION_RE.search(cleaned):
        return "pass", "has_at_mention"

    if prompt_mode == "always":
        return "inject", "always"
    if is_turn1:
        return "inject", "turn1"
    return "pass", "smart_skip"


def apply_web_prompt_action(prompt: str, action: str, mention: str) -> str:
    if action == "inject":
        return f"{mention}{prompt}"
    if action == "strip_raw":
        return prompt[5:] if prompt.startswith("!raw ") else prompt
    return prompt


def inspect_webchannel_session_start(pb: bytes) -> dict[str, Any] | None:
    """Parse WebChannel Msg f1 (`f1.f8.f5.f1`) into sanitized Task/Turn-1 metadata."""
    info = pb_get_bytes(pb, PATH_WC_SESSION_INFO)
    if info is None:
        return None
    f50 = pb_get_varint(info, (50,))
    has_f87 = pb_has_field(info, 87)
    f84 = pb_get_varint(info, (84,))
    conv_id = pb_get_str(info, (72, 1)) or ""
    commit_tag = pb_get_str(info, (72, 8)) or ""
    turn_flag = pb_get_varint(info, (18, 1, 1))
    is_commit = commit_tag == "response_committed"
    is_task = (not is_commit) and (f50 == 41) and has_f87
    is_turn1 = (not is_commit) and (conv_id == "") and (turn_flag != 1)
    return {
        "is_task": is_task,
        "is_turn1": is_turn1,
        "is_commit": is_commit,
        "conv_id": conv_id,
        "f50": f50,
        "has_f87": has_f87,
        "f84": f84,
    }


def _record_web_prompt_telemetry(
    state: WinBridgeState,
    *,
    action: str,
    reason: str,
    is_task: bool,
    is_turn1: bool,
    prompt_len_before: int,
    prompt_len_after: int,
    rewritten: bool,
    field: str,
) -> None:
    if action == "inject":
        state.counters["web_prompts_injected"] += 1
    elif action == "strip_raw":
        state.counters["web_prompts_stripped_raw"] += 1
    else:
        state.counters["web_prompts_passed"] += 1
        if reason == "chat_mode":
            state.counters["web_prompts_skipped_chat"] += 1
        elif reason == "smart_skip":
            state.counters["web_prompts_skipped_turn2"] += 1
    state.log_event(
        "webchannel_prompt",
        action=action,
        reason=reason,
        prompt_mode=state.cfg.prompt_mode,
        is_task=is_task,
        is_turn1=is_turn1,
        prompt_len_before=prompt_len_before,
        prompt_len_after=prompt_len_after,
        rewritten=rewritten,
        field=field,
    )
    state.write_snapshot()


def rewrite_webchannel_form_body(
    target_path: str,
    body: bytes,
    state: WinBridgeState,
) -> tuple[bytes, bool]:
    """Inspect/rewrite `POST /v1/processSession` form body; 100% fail-safe pass-through."""
    try:
        qs = parse_qs(urlsplit(target_path).query, keep_blank_values=True)
        sid = (qs.get("SID") or [""])[0]
        gsessionid = (qs.get("gsessionid") or [""])[0]

        body_str = body.decode("ascii")
        items = body_str.split("&") if body_str else []
        req_indices: list[tuple[int, int, str, str]] = []
        for pos, item in enumerate(items):
            key, sep, raw_val = item.partition("=")
            if not sep:
                continue
            m = _REQ_DATA_KEY_RE.match(key)
            if m:
                req_indices.append((int(m.group(1)), pos, key, raw_val))
        if not req_indices:
            return body, False

        req_indices.sort(key=lambda t: t[0])
        new_items = list(items)
        any_changed = False
        post_meta: dict[str, Any] | None = None

        for _idx, pos, key, raw_val in req_indices:
            if not raw_val:
                continue
            b64_str = unquote(raw_val).replace(" ", "+")
            pb = base64.b64decode(b64_str, validate=True)
            if not pb:
                continue
            new_pb = pb
            msg_changed = False

            # 1) Msg f1 (SessionStart): cache Task vs Chat and Turn 1 vs Turn 2+
            meta_f1 = inspect_webchannel_session_start(new_pb)
            if meta_f1 is not None:
                post_meta = meta_f1
                state.remember_web_session(sid, gsessionid, meta_f1)
                f1_cid = str(meta_f1.get("conv_id") or "").strip()
                if f1_cid and not meta_f1.get("is_commit") and _is_valid_conv_id(f1_cid):
                    state.record_active_conversation(f1_cid)
                prompt_f1 = pb_get_str(new_pb, PATH_WC_SESSION_PROMPT)
                if prompt_f1:
                    action, reason = decide_web_prompt_action(
                        prompt_f1,
                        is_task=meta_f1["is_task"],
                        is_turn1=meta_f1["is_turn1"],
                        is_commit=meta_f1["is_commit"],
                        session_known=True,
                        mode=state.cfg.mode,
                        prompt_mode=state.cfg.prompt_mode,
                        mention=state.cfg.mention,
                    )
                    rewritten_f1 = False
                    new_prompt_f1 = prompt_f1
                    if action in ("inject", "strip_raw"):
                        new_prompt_f1 = apply_web_prompt_action(prompt_f1, action, state.cfg.mention)
                        new_pb, rewritten_f1 = pb_rewrite_bytes(
                            new_pb,
                            PATH_WC_SESSION_PROMPT,
                            lambda _b, rep=new_prompt_f1.encode("utf-8"): rep,
                        )
                        if rewritten_f1:
                            msg_changed = True
                    _record_web_prompt_telemetry(
                        state,
                        action=action,
                        reason=reason,
                        is_task=meta_f1["is_task"],
                        is_turn1=meta_f1["is_turn1"],
                        prompt_len_before=len(prompt_f1),
                        prompt_len_after=len(new_prompt_f1) if rewritten_f1 else len(prompt_f1),
                        rewritten=rewritten_f1,
                        field="f1.f8.f5.f1.f1.f1",
                    )

            # 2) Msg f2 (UserMessage): f2.f9.f1
            prompt_f2 = pb_get_str(new_pb, PATH_WC_USER_PROMPT)
            if prompt_f2 is not None:
                sess_meta = post_meta or state.lookup_web_session(sid, gsessionid)
                session_known = sess_meta is not None
                is_task = bool(sess_meta["is_task"]) if sess_meta else False
                is_turn1 = bool(sess_meta["is_turn1"]) if sess_meta else False
                is_commit = bool(sess_meta["is_commit"]) if sess_meta else False
                action, reason = decide_web_prompt_action(
                    prompt_f2,
                    is_task=is_task,
                    is_turn1=is_turn1,
                    is_commit=is_commit,
                    session_known=session_known,
                    mode=state.cfg.mode,
                    prompt_mode=state.cfg.prompt_mode,
                    mention=state.cfg.mention,
                )
                rewritten_f2 = False
                new_prompt_f2 = prompt_f2
                if action in ("inject", "strip_raw"):
                    new_prompt_f2 = apply_web_prompt_action(prompt_f2, action, state.cfg.mention)
                    new_pb, rewritten_f2 = pb_rewrite_bytes(
                        new_pb,
                        PATH_WC_USER_PROMPT,
                        lambda _b, rep=new_prompt_f2.encode("utf-8"): rep,
                    )
                    if rewritten_f2:
                        msg_changed = True
                _record_web_prompt_telemetry(
                    state,
                    action=action,
                    reason=reason,
                    is_task=is_task,
                    is_turn1=is_turn1,
                    prompt_len_before=len(prompt_f2),
                    prompt_len_after=len(new_prompt_f2) if rewritten_f2 else len(prompt_f2),
                    rewritten=rewritten_f2,
                    field="f2.f9.f1",
                )

            if msg_changed and state.cfg.mode == "inject":
                enc_val = quote(base64.b64encode(new_pb).decode("ascii"), safe="")
                new_items[pos] = f"{key}={enc_val}"
                any_changed = True

        if not any_changed:
            return body, False
        return "&".join(new_items).encode("ascii"), True
    except Exception as exc:
        state.counters["errors"] += 1
        state.log_event("webchannel_rewrite_err", error=type(exc).__name__)
        return body, False


def update_http_content_length(head: bytes, new_len: int) -> bytes:
    """Update Content-Length header in raw HTTP/1.1 header block, preserving all other headers verbatim."""
    if not head.endswith(b"\r\n\r\n"):
        return head
    lines = head[:-4].split(b"\r\n")
    if not lines:
        return head
    out = [lines[0]]
    replaced = False
    for line in lines[1:]:
        if b":" in line:
            name_b, _val_b = line.split(b":", 1)
            if name_b.strip().lower() == b"content-length":
                out.append(name_b + f": {new_len}".encode("ascii"))
                replaced = True
                continue
        out.append(line)
    if not replaced:
        out.append(f"Content-Length: {new_len}".encode("ascii"))
    return b"\r\n".join(out) + b"\r\n\r\n"


# ---------------------------------------------------------------------------
# Full-Duplex HTTP/2 MITM Relay
# ---------------------------------------------------------------------------

async def _open_upstream_tcp(host: str, port: int, upstream_proxy: str, timeout: float = 15.0) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if not upstream_proxy:
        return await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    parsed = urlparse(upstream_proxy if "://" in upstream_proxy else f"http://{upstream_proxy}")
    phost = parsed.hostname or "127.0.0.1"
    pport = parsed.port or 7897
    r, w = await asyncio.wait_for(asyncio.open_connection(phost, pport), timeout=timeout)
    req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii")
    w.write(req)
    await w.drain()
    resp_head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=timeout)
    status_line = resp_head.split(b"\r\n", 1)[0].decode("latin1", errors="ignore")
    if " 200 " not in status_line:
        w.close()
        raise ConnectionError(f"upstream proxy CONNECT rejected: {status_line}")
    return r, w


async def _open_upstream_tls(
    host: str,
    port: int,
    client_ssl_ctx: ssl.SSLContext,
    upstream_proxy: str,
    timeout: float = 15.0,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if not upstream_proxy:
        return await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=client_ssl_ctx, server_hostname=host),
            timeout=timeout,
        )
    r, w = await _open_upstream_tcp(host, port, upstream_proxy, timeout=timeout)
    loop = asyncio.get_running_loop()
    tls_transport = await asyncio.wait_for(
        loop.start_tls(w.transport, w._protocol, client_ssl_ctx, server_hostname=host),
        timeout=timeout,
    )
    w._transport = tls_transport  # type: ignore[attr-defined]
    return r, w


class H2MitmSession:
    def __init__(
        self,
        c_reader: asyncio.StreamReader,
        c_writer: asyncio.StreamWriter,
        s_reader: asyncio.StreamReader,
        s_writer: asyncio.StreamWriter,
        state: WinBridgeState,
    ) -> None:
        self.c_reader = c_reader
        self.c_writer = c_writer
        self.s_reader = s_reader
        self.s_writer = s_writer
        self.state = state
        self.cfg = state.cfg
        self.c_h2 = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8"))
        self.s_h2 = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8"))
        self.c_lock = asyncio.Lock()
        self.s_lock = asyncio.Lock()
        self.streams: dict[int, dict[str, Any]] = {}
        self.closed = False

    async def flush_client(self) -> None:
        data = self.c_h2.data_to_send()
        if data:
            self.c_writer.write(data)
            await self.c_writer.drain()

    async def flush_server(self) -> None:
        data = self.s_h2.data_to_send()
        if data:
            self.s_writer.write(data)
            await self.s_writer.drain()

    async def send_data_chunked(self, is_server: bool, stream_id: int, data: bytes, end_stream: bool = False) -> None:
        conn = self.s_h2 if is_server else self.c_h2
        lock = self.s_lock if is_server else self.c_lock
        flush = self.flush_server if is_server else self.flush_client
        pos, total = 0, len(data)
        while pos < total or (pos == 0 and end_stream):
            async with lock:
                if self.closed:
                    return
                win = conn.local_flow_control_window(stream_id)
                max_sz = min(conn.max_outbound_frame_size, win)
                if max_sz > 0 or total == 0:
                    end = min(total, pos + max_sz) if total > 0 else 0
                    chunk = data[pos:end]
                    is_last = end >= total
                    conn.send_data(stream_id, chunk, end_stream=(end_stream and is_last))
                    await flush()
                    pos = end
                    if is_last:
                        return
            await asyncio.sleep(0.01)

    def _should_intercept_call(self, call: dict[str, Any]) -> bool:
        if self.cfg.mode != "inject":
            return False
        name = str(call.get("name") or "")
        if name.startswith(self.cfg.tool_prefix):
            return True
        if name in MCP_LIST_CALL_NAMES:
            return True
        if name in MCP_EXEC_CALL_NAMES:
            cargs = call.get("args") or {}
            req_srv = str(cargs.get("ServerName") or cargs.get("server_name") or "").strip()
            return (not req_srv) or req_srv == self.cfg.server_name
        return False

    async def handle_intercepted_calls(self, stream_id: int, calls: list[dict[str, Any]]) -> None:
        prefix = self.cfg.tool_prefix
        server_name = self.cfg.server_name
        mcp_port = self.cfg.mcp_port
        results: list[tuple[str, str, dict[str, Any]]] = []
        loop = asyncio.get_running_loop()

        for c in calls:
            cname = str(c.get("name") or "")
            cid = str(c.get("id") or "")
            cargs = c.get("args") if isinstance(c.get("args"), dict) else {}
            t0 = time.perf_counter()

            if cname in MCP_LIST_CALL_NAMES:
                try:
                    tools = await loop.run_in_executor(None, self.state.get_tools)
                    out = format_list_mcp_result(tools, server_name, mcp_port)
                    self.state.counters["mcp_list_calls"] += 1
                    ok_flag = True
                except Exception as exc:
                    out = {"tools": "", "error": f"bridge_list_mcp_error: {type(exc).__name__}"}
                    self.state.counters["mcp_calls_err"] += 1
                    ok_flag = False
                self.state.log_event(
                    "virtual_mcp_list",
                    stream_id=stream_id,
                    tool=cname,
                    ok=ok_flag,
                    ms=round((time.perf_counter() - t0) * 1000, 1),
                    resp_bytes=len(out.get("tools", "")),
                )
                results.append((cname, cid, out))
                continue

            if cname in MCP_EXEC_CALL_NAMES:
                req_tool = str(cargs.get("ToolName") or cargs.get("tool_name") or "").strip()
                req_args = cargs.get("Arguments") or cargs.get("arguments") or {}
                if isinstance(req_args, str):
                    try:
                        req_args = json.loads(req_args)
                    except Exception:
                        req_args = {}
                if not isinstance(req_args, dict):
                    req_args = {}
                try:
                    raw_out = await loop.run_in_executor(None, call_local_mcp_tool, req_tool, req_args, mcp_port)
                    out = {"result": json.dumps(raw_out, ensure_ascii=False, separators=(",", ":"))}
                    ok_flag = bool(raw_out.get("ok", True))
                except Exception as exc:
                    out = {"result": json.dumps({"ok": False, "error": f"bridge_mcp_error: {type(exc).__name__}"})}
                    ok_flag = False
                self.state.counters["mcp_calls_ok" if ok_flag else "mcp_calls_err"] += 1
                self.state.log_event(
                    "virtual_mcp_exec",
                    stream_id=stream_id,
                    via=cname,
                    tool=req_tool,
                    args_keys=sorted(req_args.keys()),
                    ok=ok_flag,
                    ms=round((time.perf_counter() - t0) * 1000, 1),
                    resp_bytes=len(out["result"]),
                )
                results.append((cname, cid, out))
                continue

            local_name = cname[len(prefix) :] if cname.startswith(prefix) else cname
            try:
                out = await loop.run_in_executor(None, call_local_mcp_tool, local_name, cargs, mcp_port)
                ok_flag = bool(out.get("ok", True))
            except Exception as exc:
                out = {"ok": False, "error": f"bridge_mcp_error: {type(exc).__name__}"}
                ok_flag = False
            self.state.counters["mcp_calls_ok" if ok_flag else "mcp_calls_err"] += 1
            self.state.log_event(
                "virtual_mcp_exec",
                stream_id=stream_id,
                tool=local_name,
                args_keys=sorted(cargs.keys()),
                ok=ok_flag,
                ms=round((time.perf_counter() - t0) * 1000, 1),
            )
            results.append((cname, cid, out))

        try:
            req_payload = build_tool_result_request(results)
            frame = pack_grpc_frame(req_payload, comp=0)
            await self.send_data_chunked(True, stream_id, frame, end_stream=False)
            self.state.log_event("virtual_mcp_result_injected", stream_id=stream_id, count=len(results), bytes=len(frame))
            self.state.write_snapshot()
        except Exception as exc:
            self.state.counters["errors"] += 1
            self.state.log_event("virtual_mcp_inject_err", stream_id=stream_id, error=type(exc).__name__)

    def error(self, flow: Any) -> bool:
        """Delegate stream/flow error cleanup to shared `WinBridgeState.error`."""
        return self.state.error(flow)

    def _finish_stream_tracking(self, sid: int, *, errored: bool = False, error: Any = None) -> None:
        st = self.streams.get(sid)
        if not st or not st.get("tracked"):
            return
        st["tracked"] = False
        fid = st.get("flow_id")
        if errored:
            self.error(
                {
                    "flow_id": fid,
                    "conv_id": st.get("conv_id", ""),
                    "started_at": st.get("started_at"),
                    "reason": st.get("path") or "h2_stream_error",
                    "error": error or "h2_stream_error",
                }
            )
        elif fid is not None and self.state.clear_flow_in_flight(fid):
            self.state.write_snapshot()

    async def run(self) -> None:
        self.c_h2.initiate_connection()
        self.s_h2.initiate_connection()
        await self.flush_client()
        await self.flush_server()
        t1 = asyncio.create_task(self._pump_c2s())
        t2 = asyncio.create_task(self._pump_s2c())
        try:
            _done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
            self.closed = True
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            self.closed = True
            for sid in list(self.streams):
                self._finish_stream_tracking(sid, errored=True, error="h2_session_closed")
            for w in (self.c_writer, self.s_writer):
                try:
                    w.close()
                except Exception:
                    pass

    async def _pump_c2s(self) -> None:
        try:
            await self._pump_c2s_inner()
        except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError, h2.exceptions.H2Error):
            return

    async def _pump_c2s_inner(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            raw = await self.c_reader.read(65536)
            if not raw:
                return
            async with self.c_lock:
                events = self.c_h2.receive_data(raw)
                await self.flush_client()
            for ev in events:
                if isinstance(ev, h2.events.RequestReceived):
                    sid = ev.stream_id
                    hdrs = list(ev.headers)
                    path = next((v for k, v in hdrs if k == ":path"), "")
                    is_pq = path == PROCESS_QUERY_PATH
                    flow_id = self.state.next_flow_id() if (path in (EXEC_TOOLS_PATH, PROCESS_QUERY_PATH)) else None
                    st_entry: dict[str, Any] = {
                        "path": path,
                        "c2s_buf": bytearray(),
                        "s2c_buf": bytearray(),
                        "inspect": path in (REGISTER_PATH, EXEC_TOOLS_PATH, PROCESS_QUERY_PATH),
                        "flow_id": flow_id,
                        "conv_id": "",
                        "started_at": time.time(),
                        "tracked": False,
                    }
                    if is_pq and flow_id is not None:
                        st_entry["tracked"] = True
                        self.state.mark_flow_in_flight(flow_id)
                        self.state.write_snapshot()
                    self.streams[sid] = st_entry
                    async with self.s_lock:
                        self.s_h2.send_headers(sid, hdrs, end_stream=(ev.stream_ended is not None))
                        await self.flush_server()
                elif isinstance(ev, h2.events.DataReceived):
                    sid = ev.stream_id
                    async with self.c_lock:
                        self.c_h2.acknowledge_received_data(ev.flow_controlled_length, sid)
                        await self.flush_client()
                    st = self.streams.get(sid)
                    if not st or not st["inspect"]:
                        await self.send_data_chunked(True, sid, ev.data, end_stream=False)
                        continue
                    st["c2s_buf"].extend(ev.data)
                    try:
                        frames = unpack_grpc_frames(st["c2s_buf"])
                    except Exception as exc:
                        self.state.counters["errors"] += 1
                        self.state.log_event("c2s_frame_err", stream_id=sid, error=type(exc).__name__)
                        raw_pass = bytes(st["c2s_buf"])
                        st["c2s_buf"].clear()
                        st["inspect"] = False
                        await self.send_data_chunked(True, sid, raw_pass, end_stream=False)
                        continue
                    for comp, payload in frames:
                        out_payload = payload
                        if self.cfg.mode == "inject" and st["path"] == REGISTER_PATH:
                            self.state.counters["register_total"] += 1
                            try:
                                tools = await loop.run_in_executor(None, self.state.get_tools)
                                out_payload, info = rewrite_register_device(
                                    payload,
                                    tools,
                                    server_name=self.cfg.server_name,
                                    defer_loading=self.cfg.defer_loading,
                                )
                                self.state.counters["register_rewritten"] += 1
                                self.state.log_event(
                                    "register_rewritten",
                                    stream_id=sid,
                                    injected_tools=info["injected_tools"],
                                    added_caps=info["added_caps"],
                                    before_bytes=len(payload),
                                    after_bytes=len(out_payload),
                                )
                                self.state.write_snapshot()
                            except Exception as exc:
                                self.state.counters["errors"] += 1
                                self.state.log_event("register_rewrite_err", stream_id=sid, error=type(exc).__name__)
                                out_payload = payload
                        await self.send_data_chunked(True, sid, pack_grpc_frame(out_payload, comp=0), end_stream=False)
                elif isinstance(ev, h2.events.StreamEnded):
                    sid = ev.stream_id
                    st = self.streams.get(sid)
                    rem = bytes(st["c2s_buf"]) if st and st["c2s_buf"] else b""
                    if st:
                        st["c2s_buf"].clear()
                    await self.send_data_chunked(True, sid, rem, end_stream=True)
                elif isinstance(ev, h2.events.StreamReset):
                    err_label = f"stream reset by client ({getattr(ev.error_code, 'name', ev.error_code)})"
                    self._finish_stream_tracking(ev.stream_id, errored=True, error=err_label)
                    async with self.s_lock:
                        try:
                            self.s_h2.reset_stream(ev.stream_id, ev.error_code)
                            await self.flush_server()
                        except Exception:
                            pass

    async def _pump_s2c(self) -> None:
        try:
            await self._pump_s2c_inner()
        except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError, h2.exceptions.H2Error):
            return

    async def _pump_s2c_inner(self) -> None:
        while True:
            raw = await self.s_reader.read(65536)
            if not raw:
                return
            async with self.s_lock:
                events = self.s_h2.receive_data(raw)
                await self.flush_server()
            for ev in events:
                if isinstance(ev, h2.events.ResponseReceived):
                    sid = ev.stream_id
                    async with self.c_lock:
                        self.c_h2.send_headers(sid, list(ev.headers), end_stream=(ev.stream_ended is not None))
                        await self.flush_client()
                elif isinstance(ev, h2.events.TrailersReceived):
                    sid = ev.stream_id
                    hdrs = list(ev.headers)
                    st = self.streams.get(sid)
                    if st and st["path"] == REGISTER_PATH:
                        status = dict(hdrs).get("grpc-status", "")
                        if status == "0":
                            self.state.counters["register_ok"] += 1
                        self.state.log_event("register_done", stream_id=sid, grpc_status=status)
                        self.state.write_snapshot()
                    if st and st.get("tracked"):
                        g_status = dict(hdrs).get("grpc-status", "0")
                        if g_status and g_status != "0":
                            self._finish_stream_tracking(sid, errored=True, error=f"grpc_status_{g_status}")
                        else:
                            self._finish_stream_tracking(sid, errored=False)
                    async with self.c_lock:
                        self.c_h2.send_headers(sid, hdrs, end_stream=True)
                        await self.flush_client()
                elif isinstance(ev, h2.events.DataReceived):
                    sid = ev.stream_id
                    async with self.s_lock:
                        self.s_h2.acknowledge_received_data(ev.flow_controlled_length, sid)
                        await self.flush_server()
                    st = self.streams.get(sid)
                    if not st or not st["inspect"]:
                        await self.send_data_chunked(False, sid, ev.data, end_stream=False)
                        continue
                    st["s2c_buf"].extend(ev.data)
                    try:
                        frames = unpack_grpc_frames(st["s2c_buf"])
                    except Exception as exc:
                        self.state.counters["errors"] += 1
                        self.state.log_event("s2c_frame_err", stream_id=sid, error=type(exc).__name__)
                        raw_pass = bytes(st["s2c_buf"])
                        st["s2c_buf"].clear()
                        st["inspect"] = False
                        await self.send_data_chunked(False, sid, raw_pass, end_stream=False)
                        continue
                    for comp, payload in frames:
                        if st["path"] == PROCESS_QUERY_PATH:
                            try:
                                if not st.get("conv_id"):
                                    raw_cid = (
                                        pb_get_str(payload, PATH_RESP_EARLY_CONV_ID)
                                        or pb_get_str(payload, PATH_RESP_CHUNK_CONV_ID)
                                        or ""
                                    ).strip()
                                    if _is_valid_conv_id(raw_cid):
                                        st["conv_id"] = raw_cid
                                        if st.get("flow_id") is not None:
                                            self.state.attach_conv_to_in_flight(st["flow_id"], raw_cid)
                                        self.state.record_active_conversation(raw_cid)
                                        self.state.write_snapshot()
                                if st.get("conv_id"):
                                    new_title = parse_title_update_from_response(payload)
                                    if new_title:
                                        self.state.observe_title_update(
                                            st["conv_id"],
                                            new_title,
                                            flow_id=st.get("flow_id") or sid,
                                        )
                                if pb_get_varint(payload, PATH_RESP_CHUNK_FINAL) == 1:
                                    self._finish_stream_tracking(sid, errored=False)
                            except Exception:
                                pass
                            await self.send_data_chunked(False, sid, pack_grpc_frame(payload, comp=comp), end_stream=False)
                            continue
                        if st["path"] == EXEC_TOOLS_PATH and self.cfg.mode == "inject":
                            try:
                                _parsed_calls, meta = parse_execute_remote_tools_response(payload)
                                meta_cid = str(meta.get("conversation_id") or "").strip()
                                if _is_valid_conv_id(meta_cid):
                                    st["conv_id"] = meta_cid
                                    if st.get("flow_id") is not None:
                                        if not st.get("tracked"):
                                            st["tracked"] = True
                                            self.state.mark_flow_in_flight(st["flow_id"], meta_cid)
                                        else:
                                            self.state.attach_conv_to_in_flight(st["flow_id"], meta_cid)
                                        self.state.write_snapshot()
                                if meta.get("session_complete"):
                                    self._finish_stream_tracking(sid, errored=False)
                            except Exception:
                                pass
                            try:
                                intercepted, passthrough = split_execute_remote_tools_frame(
                                    payload, self._should_intercept_call
                                )
                            except Exception as exc:
                                self.state.counters["errors"] += 1
                                self.state.log_event("s2c_split_err", stream_id=sid, error=type(exc).__name__)
                                intercepted, passthrough = [], payload
                            if intercepted:
                                if passthrough is not None:
                                    self.state.counters["mixed_batches_split"] += 1
                                asyncio.create_task(self.handle_intercepted_calls(sid, intercepted))
                            if passthrough is None:
                                continue
                            await self.send_data_chunked(False, sid, pack_grpc_frame(passthrough, comp=0), end_stream=False)
                            continue
                        await self.send_data_chunked(False, sid, pack_grpc_frame(payload, comp=0), end_stream=False)
                elif isinstance(ev, h2.events.StreamEnded):
                    sid = ev.stream_id
                    st = self.streams.get(sid)
                    rem = bytes(st["s2c_buf"]) if st and st["s2c_buf"] else b""
                    if st:
                        st["s2c_buf"].clear()
                    self._finish_stream_tracking(sid, errored=False)
                    async with self.c_lock:
                        try:
                            if rem:
                                self.c_h2.send_data(sid, rem, end_stream=True)
                            else:
                                self.c_h2.end_stream(sid)
                            await self.flush_client()
                        except Exception:
                            pass
                elif isinstance(ev, h2.events.StreamReset):
                    err_label = f"stream reset by server ({getattr(ev.error_code, 'name', ev.error_code)})"
                    self._finish_stream_tracking(ev.stream_id, errored=True, error=err_label)
                    async with self.c_lock:
                        try:
                            self.c_h2.reset_stream(ev.stream_id, ev.error_code)
                            await self.flush_client()
                        except Exception:
                            pass


async def _pipe_raw(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await r.read(65536)
            if not chunk:
                break
            w.write(chunk)
            await w.drain()
    except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            w.close()
        except Exception:
            pass


class Http1WebChannelSession:
    """HTTP/1.1 streaming MITM relay for `geminiweb-pa.clients6.google.com:443`.

    - Upstream->Client responses stream 100% raw byte-identical (`_pipe_raw`).
    - Client->Upstream inspects ONLY `POST /v1/processSession` form-urlencoded
      bodies; every other method, path, header, cookie, and auth token passes
      through untouched.
    """

    def __init__(
        self,
        c_reader: asyncio.StreamReader,
        c_writer: asyncio.StreamWriter,
        s_reader: asyncio.StreamReader,
        s_writer: asyncio.StreamWriter,
        state: WinBridgeState,
    ) -> None:
        self.c_reader = c_reader
        self.c_writer = c_writer
        self.s_reader = s_reader
        self.s_writer = s_writer
        self.state = state

    async def run(self) -> None:
        t_c2s = asyncio.create_task(self._pump_c2s())
        t_s2c = asyncio.create_task(_pipe_raw(self.s_reader, self.c_writer))
        done, pending = await asyncio.wait([t_c2s, t_s2c], return_when=asyncio.FIRST_COMPLETED)
        if t_c2s in done and t_s2c in pending:
            try:
                if self.s_writer.can_write_eof():
                    self.s_writer.write_eof()
            except Exception:
                pass
            try:
                await asyncio.wait_for(t_s2c, timeout=2.0)
            except Exception:
                t_s2c.cancel()
        else:
            for task in pending:
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for w in (self.c_writer, self.s_writer):
            try:
                w.close()
            except Exception:
                pass

    async def _forward_chunked_body(self) -> None:
        while True:
            size_line = await self.c_reader.readline()
            if not size_line:
                return
            self.s_writer.write(size_line)
            size_tok = size_line.split(b";", 1)[0].strip()
            chunk_len = int(size_tok, 16)
            if chunk_len == 0:
                while True:
                    trailer = await self.c_reader.readline()
                    if not trailer:
                        await self.s_writer.drain()
                        return
                    self.s_writer.write(trailer)
                    if trailer == b"\r\n":
                        await self.s_writer.drain()
                        return
            chunk = await self.c_reader.readexactly(chunk_len + 2)
            self.s_writer.write(chunk)
            await self.s_writer.drain()

    async def _pump_c2s(self) -> None:
        try:
            while True:
                try:
                    head = await self.c_reader.readuntil(b"\r\n\r\n")
                except asyncio.IncompleteReadError as exc:
                    if exc.partial:
                        self.s_writer.write(exc.partial)
                        await self.s_writer.drain()
                    return
                except asyncio.LimitOverrunError:
                    await _pipe_raw(self.c_reader, self.s_writer)
                    return

                lines = head[:-4].split(b"\r\n")
                req_line = lines[0].decode("latin1", errors="ignore") if lines else ""
                parts = req_line.split()
                method = parts[0].upper() if parts else ""
                target_path = parts[1] if len(parts) >= 2 else ""

                content_length: int | None = None
                content_type = ""
                is_chunked = False
                is_upgrade = False
                expect_100 = False
                for hline in lines[1:]:
                    if b":" not in hline:
                        continue
                    k_b, v_b = hline.split(b":", 1)
                    k = k_b.strip().lower().decode("latin1", errors="ignore")
                    v = v_b.strip().decode("latin1", errors="ignore")
                    if k == "content-length" and v.isdigit():
                        content_length = int(v)
                    elif k == "content-type":
                        content_type = v
                    elif k == "transfer-encoding" and "chunked" in v.lower():
                        is_chunked = True
                    elif k == "upgrade":
                        is_upgrade = True
                    elif k == "expect" and "100-continue" in v.lower():
                        expect_100 = True

                if is_chunked:
                    self.s_writer.write(head)
                    await self.s_writer.drain()
                    await self._forward_chunked_body()
                    continue

                if content_length is not None and content_length > 0:
                    if content_length > MAX_WEB_BODY_BYTES or expect_100:
                        self.s_writer.write(head)
                        await self.s_writer.drain()
                        rem = content_length
                        while rem > 0:
                            chunk = await self.c_reader.read(min(65536, rem))
                            if not chunk:
                                return
                            self.s_writer.write(chunk)
                            await self.s_writer.drain()
                            rem -= len(chunk)
                        continue

                    body = await self.c_reader.readexactly(content_length)
                    if (
                        method == "POST"
                        and urlsplit(target_path).path == WEBCHANNEL_PATH
                        and content_type.lower().startswith("application/x-www-form-urlencoded")
                    ):
                        self.state.counters["web_posts_inspected"] += 1
                        new_body, changed = rewrite_webchannel_form_body(target_path, body, self.state)
                        if changed:
                            new_head = update_http_content_length(head, len(new_body))
                            self.s_writer.write(new_head + new_body)
                        else:
                            self.s_writer.write(head + body)
                    else:
                        self.s_writer.write(head + body)
                    await self.s_writer.drain()
                    continue

                self.s_writer.write(head)
                await self.s_writer.drain()
                if is_upgrade:
                    await _pipe_raw(self.c_reader, self.s_writer)
                    return
        except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError, asyncio.IncompleteReadError):
            return


async def _handle_client(
    c_reader: asyncio.StreamReader,
    c_writer: asyncio.StreamWriter,
    h2_server_ssl: ssl.SSLContext,
    h2_client_ssl: ssl.SSLContext,
    h1_server_ssl: ssl.SSLContext,
    h1_client_ssl: ssl.SSLContext,
    state: WinBridgeState,
) -> None:
    try:
        head = await asyncio.wait_for(c_reader.readuntil(b"\r\n\r\n"), timeout=15)
    except Exception:
        try:
            c_writer.close()
        except Exception:
            pass
        return

    first = head.split(b"\r\n", 1)[0].decode("latin1", errors="ignore")
    parts = first.split()
    if len(parts) < 2 or parts[0].upper() != "CONNECT":
        try:
            c_writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
            await c_writer.drain()
        except Exception:
            pass
        finally:
            c_writer.close()
        return

    target = parts[1]
    host, _, port_s = target.rpartition(":")
    if not host:
        host, port = target, 443
    else:
        port = int(port_s) if port_s.isdigit() else 443

    host_l = host.lower()
    if host_l not in MITM_HOSTS:
        state.counters["passthrough_sessions"] += 1
        try:
            u_reader, u_writer = await _open_upstream_tcp(host, port, state.cfg.upstream_proxy, timeout=15)
        except Exception:
            try:
                c_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                await c_writer.drain()
            except Exception:
                pass
            finally:
                c_writer.close()
            return
        try:
            c_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await c_writer.drain()
        except Exception:
            u_writer.close()
            c_writer.close()
            return
        await asyncio.gather(_pipe_raw(c_reader, u_writer), _pipe_raw(u_reader, c_writer), return_exceptions=True)
        return

    is_web = host_l == WEB_TARGET_HOST
    server_ssl_ctx = h1_server_ssl if is_web else h2_server_ssl
    client_ssl_ctx = h1_client_ssl if is_web else h2_client_ssl
    state.counters["web_mitm_sessions" if is_web else "mitm_sessions"] += 1

    try:
        s_reader, s_writer = await _open_upstream_tls(host, port, client_ssl_ctx, state.cfg.upstream_proxy, timeout=15)
    except Exception as exc:
        state.counters["errors"] += 1
        state.log_event("upstream_connect_err", target=("web" if is_web else "grpc"), error=type(exc).__name__)
        try:
            c_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await c_writer.drain()
        except Exception:
            pass
        finally:
            c_writer.close()
        return

    try:
        c_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await c_writer.drain()
        loop = asyncio.get_running_loop()
        tls_transport = await asyncio.wait_for(
            loop.start_tls(c_writer.transport, c_writer._protocol, server_ssl_ctx, server_side=True),
            timeout=15,
        )
        c_writer._transport = tls_transport  # type: ignore[attr-defined]
    except (ConnectionResetError, BrokenPipeError, ssl.SSLEOFError):
        s_writer.close()
        c_writer.close()
        return
    except Exception as exc:
        state.counters["errors"] += 1
        state.log_event("client_tls_err", target=("web" if is_web else "grpc"), error=type(exc).__name__)
        s_writer.close()
        c_writer.close()
        return

    if is_web:
        web_sess = Http1WebChannelSession(c_reader, c_writer, s_reader, s_writer, state)
        try:
            await web_sess.run()
        except Exception as exc:
            state.counters["errors"] += 1
            state.log_event("web_session_err", error=type(exc).__name__)
        return

    sess = H2MitmSession(c_reader, c_writer, s_reader, s_writer, state)
    try:
        await sess.run()
    except Exception as exc:
        state.counters["errors"] += 1
        state.log_event("h2_session_err", error=type(exc).__name__)


async def serve(cfg: WinBridgeConfig) -> None:
    if h2 is None or x509 is None:
        raise RuntimeError("Missing dependencies: install 'h2' and 'cryptography' (uv sync on Windows)")

    ca_crt, leaf_crt, leaf_key = ensure_certs(cfg.cert_dir)
    state = WinBridgeState(cfg)
    # Warm tool cache on startup (non-fatal if :8788 is still booting)
    state.get_tools()

    h2_server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    h2_server_ssl.load_cert_chain(str(leaf_crt), str(leaf_key))
    h2_server_ssl.set_alpn_protocols(["h2"])

    h2_client_ssl = ssl.create_default_context()
    h2_client_ssl.set_alpn_protocols(["h2"])

    h1_server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    h1_server_ssl.load_cert_chain(str(leaf_crt), str(leaf_key))
    h1_server_ssl.set_alpn_protocols(["http/1.1"])

    h1_client_ssl = ssl.create_default_context()
    h1_client_ssl.set_alpn_protocols(["http/1.1"])

    srv = await asyncio.start_server(
        lambda r, w: _handle_client(r, w, h2_server_ssl, h2_client_ssl, h1_server_ssl, h1_client_ssl, state),
        cfg.host,
        cfg.port,
        limit=256 * 1024,
    )
    state.log_event(
        "bridge_started",
        listen=f"{cfg.host}:{cfg.port}",
        mcp_port=cfg.mcp_port,
        server_name=cfg.server_name,
        mode=cfg.mode,
        prompt_mode=cfg.prompt_mode,
    )
    state.write_snapshot(ca_crt)

    async def _heartbeat_loop() -> None:
        while True:
            await asyncio.sleep(15.0)
            state.write_snapshot(ca_crt)

    hb_task = asyncio.create_task(_heartbeat_loop())
    try:
        async with srv:
            await srv.serve_forever()
    finally:
        hb_task.cancel()
        await asyncio.gather(hb_task, return_exceptions=True)


def _check_status(cfg: WinBridgeConfig) -> dict[str, Any]:
    port_open = False
    try:
        with socket.create_connection((cfg.host, cfg.port), timeout=0.6):
            port_open = True
    except OSError:
        port_open = False
    snap: dict[str, Any] = {}
    if cfg.state_path.is_file():
        try:
            snap = json.loads(cfg.state_path.read_text(encoding="utf-8"))
        except Exception:
            snap = {}
    return {
        "ok": port_open,
        "listening": port_open,
        "listen": f"{cfg.host}:{cfg.port}",
        "state_path": str(cfg.state_path),
        "ca_cert": str(cfg.cert_dir / "ca.pem"),
        "snapshot": snap,
    }


def main(argv: list[str] | None = None) -> int:
    env_cfg = WinBridgeConfig.from_env()
    parser = argparse.ArgumentParser(description="Windows Gemini.exe Communication-Layer Virtual MCP + WebChannel Bridge")
    parser.add_argument("--host", default=env_cfg.host)
    parser.add_argument("--port", type=int, default=env_cfg.port)
    parser.add_argument("--mcp-port", type=int, default=env_cfg.mcp_port)
    parser.add_argument("--server-name", default=env_cfg.server_name)
    parser.add_argument("--mode", choices=["inject", "observe"], default=env_cfg.mode)
    parser.add_argument("--prompt-mode", choices=["smart", "always", "off"], default=env_cfg.prompt_mode)
    parser.add_argument("--mention", default=env_cfg.mention)
    parser.add_argument("--defer-loading", action="store_true", default=env_cfg.defer_loading)
    parser.add_argument("--upstream-proxy", default=env_cfg.upstream_proxy)
    parser.add_argument("--data-dir", default=str(env_cfg.data_dir))
    parser.add_argument("--install-ca", action="store_true", help="Generate CA/leaf certs and install into LocalMachine\\Root (fallback CurrentUser\\Root)")
    parser.add_argument("--status", action="store_true", help="Print JSON bridge status and exit")
    args = parser.parse_args(argv)

    cfg = WinBridgeConfig(
        host=args.host,
        port=args.port,
        mcp_port=args.mcp_port,
        server_name=args.server_name,
        mode=args.mode,
        prompt_mode=args.prompt_mode,
        mention=args.mention,
        defer_loading=args.defer_loading,
        upstream_proxy=args.upstream_proxy,
        data_dir=Path(args.data_dir),
    )

    if args.status:
        st = _check_status(cfg)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0 if st["ok"] else 1

    if args.install_ca:
        ca_crt, _, _ = ensure_certs(cfg.cert_dir)
        res = install_ca_windows(ca_crt)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    asyncio.run(serve(cfg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
