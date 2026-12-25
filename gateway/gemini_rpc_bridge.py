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
from collections import OrderedDict
import gzip
import http.client as http_client
import json
import os
from pathlib import Path
import re
import socket
import struct
import sys
import threading
import time
from typing import Any, Callable

# Ensure repo root is importable when loaded via `mitmdump -s gateway/gemini_rpc_bridge.py`
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:
    from core.connectors import LOCAL_NAME
except Exception:
    LOCAL_NAME = os.environ.get("FAST_HOST_LOCAL_NAME", "win-host" if os.name == "nt" else "host")

try:
    from mitmproxy import http, tls  # type: ignore
except ImportError:  # Allow importing & unit testing outside mitmproxy's venv
    http = None  # type: ignore
    tls = None  # type: ignore

TARGET_HOSTS = frozenset({
    "oxygen.pa.googleapis.com",
    "robinfrontend-pa.googleapis.com",
    "webchannel-robinfrontend-pa.googleapis.com",
})

PROCESS_QUERY_PATH = "/assistant.mobile.robin.RobinService/ProcessQuery"
REGISTER_DEVICE_PATH = "/assistant.mobile.robin.notify.GeminiNotifyService/RegisterDevice"
_CAP_ANCHOR_IDS = frozenset({379, 451, 453, 467, 491, 506, 524, 558, 559, 579, 609})

# Protobuf field paths verified against live Gemini.app ProcessQuery captures
PATH_REQ1_PROMPT: tuple[int, ...] = (1000, 1001, 1, 1, 1)
PATH_REQ1_CONV_ID: tuple[int, ...] = (1000, 1001, 1, 46, 1)
PATH_REQ1_LOCAL_TOOLS: tuple[int, ...] = (1000, 1001, 1, 51, 3, 2)
PATH_REQ1_LOCAL_CAPS: tuple[int, ...] = (1000, 1001, 1, 51, 3, 7)
PATH_REQ1_CLIENT_CTX_CAPS_A: tuple[int, ...] = (1000, 1, 6, 2)
PATH_REQ1_CLIENT_CTX_CAPS_B: tuple[int, ...] = (1000, 1001, 1, 13, 6, 2)
PATH_REQ3_PROMPT: tuple[int, ...] = (1007, 1)

PATH_RESP_EARLY_CONV_ID: tuple[int, ...] = (1014, 1, 1)
PATH_RESP_CHUNK_CONV_ID: tuple[int, ...] = (1003, 1, 2, 1)
PATH_RESP_CHUNK_FINAL: tuple[int, ...] = (1003, 1, 9)
PATH_RESP_STEPS_LIVE: tuple[int, ...] = (1003, 1, 6)
PATH_RESP_STEPS_FINAL: tuple[int, ...] = (1003, 1, 8)

LOCAL_MCP_PREFIX = b"custom_local_mcp__"
NATIVE_FALLBACK_MARKERS = (
    b"client:run_command",
    b"client:list_dir",
    b"client:view_file",
    b"first_party_group__",
)
COMPACTION_MARKERS = (
    b"compaction_payload",
    b"is_compacted",
    b"context_compacted",
    b"conversation_compacted",
)

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_AT_MENTION_RE = re.compile(r"(?:^|\s)@[A-Za-z0-9_-]+(?=\Z|[ \t])")

MAX_GRPC_FRAME_BYTES = 50 * 1024 * 1024
MAX_TRACKED_CONVERSATIONS = 200
LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
LOG_KEEP_LINES = 1000

DEFAULT_LOG_PATH = Path(os.environ.get("FAST_HOST_BRIDGE_LOG", "/tmp/gemini-rpc-bridge.jsonl"))
DEFAULT_STATE_PATH = Path(os.environ.get("FAST_HOST_BRIDGE_STATE", "/tmp/gemini-rpc-bridge-state.json"))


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


def _decode_packed_cap_list(buf: bytes) -> list[int] | None:
    """Return packed varint ints if `buf` looks strictly like a capability enum list."""
    if len(buf) < 4 or len(buf) > 2048:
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
    """Recursively find and filter capability packed-varint lists across a protobuf message."""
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
            cap_list = _decode_packed_cap_list(val)
            if cap_list is not None:
                if any(v in drop for v in cap_list):
                    new_b, rem = strip_packed_varints(val, drop)
                    if rem:
                        out.extend(encode_ld_field(fnum, new_b))
                        hits[path] = rem
                        changed = True
                        continue
            elif depth < max_depth and len(val) >= 6:
                child_new, child_hits = strip_caps_recursive(val, drop, path, depth + 1, max_depth)
                if child_hits:
                    out.extend(encode_ld_field(fnum, child_new))
                    hits.update(child_hits)
                    changed = True
                    continue
        out.extend(raw)
    return (bytes(out), hits) if changed else (buf, {})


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
        log_path: Path = DEFAULT_LOG_PATH,
        state_path: Path = DEFAULT_STATE_PATH,
    ) -> None:
        self.mode = mode  # smart | always | observe
        self.mention = mention
        self.reanchor_turns = reanchor_turns
        self.strip_caps = strip_caps
        self.log_path = log_path
        self.state_path = state_path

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
            tok = tok.strip()
            if tok.isdigit():
                caps.add(int(tok))
        return cls(
            mode=mode,
            mention=mention,
            reanchor_turns=reanchor,
            strip_caps=frozenset(caps),
            log_path=Path(os.environ.get("FAST_HOST_BRIDGE_LOG", str(DEFAULT_LOG_PATH))),
            state_path=Path(os.environ.get("FAST_HOST_BRIDGE_STATE", str(DEFAULT_STATE_PATH))),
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
    ) -> None:
        self.turns = turns
        self.turns_since_anchor = turns_since_anchor
        self.needs_reanchor = needs_reanchor
        self.healthy_local_mcp_turns = healthy_local_mcp_turns
        self.last_action = last_action
        self.last_reason = last_reason
        self.last_seen = last_seen

    def to_dict(self) -> dict[str, Any]:
        return {
            "turns": self.turns,
            "turns_since_anchor": self.turns_since_anchor,
            "needs_reanchor": self.needs_reanchor,
            "healthy_local_mcp_turns": self.healthy_local_mcp_turns,
            "last_action": self.last_action,
            "last_reason": self.last_reason,
            "last_seen": round(self.last_seen, 3),
        }


class FlowDecision:
    def __init__(self, flow_id: int) -> None:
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
        self.saw_compaction: bool = False
        self.resp_finalized: bool = False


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
        self.conversations: OrderedDict[str, ConversationState] = OrderedDict()
        self.counters: dict[str, int] = {
            "alpn_rewrites": 0,
            "tls_ok": 0,
            "tls_fail": 0,
            "pq_total": 0,
            "injected": 0,
            "stripped_raw": 0,
            "passed": 0,
            "reanchors_armed": 0,
            "errors": 0,
        }

    def next_flow_id(self) -> int:
        self._flow_seq += 1
        return self._flow_seq

    def _get_or_create_conv(self, conv_id: str) -> ConversationState:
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
        snapshot = {
            "pid": os.getpid(),
            "started_at": round(self.started_at, 3),
            "updated_at": round(time.time(), 3),
            "mode": self.config.mode,
            "mention": self.config.mention,
            "reanchor_turns": self.config.reanchor_turns,
            "strip_caps": sorted(self.config.strip_caps),
            "counters": dict(self.counters),
            "conversations": {cid: st.to_dict() for cid, st in self.conversations.items()},
        }
        try:
            self.config.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config.state_path.with_name(f"{self.config.state_path.name}.tmp.{os.getpid()}")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.config.state_path)
        except Exception:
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

    def _apply_prompt_action(self, prompt: str, action: str) -> str:
        if action == "inject":
            return f"{self.config.mention}{prompt}"
        if action == "strip_raw":
            if prompt.startswith("!raw "):
                return prompt[5:]
            return prompt
        return prompt

    def decide_and_rewrite_request_frame(
        self, payload: bytes, state: FlowDecision
    ) -> tuple[bytes, bool]:
        """Inspect and optionally rewrite a decompressed ProcessQuery request frame."""
        # Case A: Req Frame 1 (`f1000.f1001.f1.f1.f1`)
        prompt1 = get_str_at_path(payload, PATH_REQ1_PROMPT)
        if prompt1 is not None and not state.frame1_seen:
            state.frame1_seen = True
            self.counters["pq_total"] += 1
            conv_id = get_str_at_path(payload, PATH_REQ1_CONV_ID) or ""
            has_local_mcp, mcp_count = self.inspect_local_mcp_tools(payload)
            state.conv_id = conv_id
            state.has_local_mcp = has_local_mcp
            state.local_mcp_count = mcp_count

            action, reason, anchored = self._decide_for_prompt(prompt1, conv_id, has_local_mcp)
            state.action = action
            state.reason = reason
            state.anchored_on_req = anchored

            if action == "inject":
                self.counters["injected"] += 1
            elif action == "strip_raw":
                self.counters["stripped_raw"] += 1
            else:
                self.counters["passed"] += 1

            # Update known conversation state immediately; Turn 1 (no conv_id yet) binds on response.
            if conv_id:
                self._record_request_on_conv(conv_id, action, reason, anchored)

            new_payload = payload
            changed = False
            if action in ("inject", "strip_raw"):
                def _xform(raw_b: bytes) -> bytes:
                    return self._apply_prompt_action(raw_b.decode("utf-8"), action).encode("utf-8")
                new_payload, changed = rewrite_bytes_at_path(new_payload, PATH_REQ1_PROMPT, _xform)

            caps_stripped: dict[str, list[int]] = {}
            if self.config.strip_caps and has_local_mcp and self.config.mode != "observe":
                new_payload, caps_stripped = strip_caps_recursive(new_payload, self.config.strip_caps)
                if caps_stripped:
                    changed = True

            new_len = len(self._apply_prompt_action(prompt1, action)) if action in ("inject", "strip_raw") else len(prompt1)
            self.log_event(
                "pq_frame1",
                flow_id=state.flow_id,
                conv_id=conv_id or "<new>",
                mode=self.config.mode,
                action=action,
                reason=reason,
                has_local_mcp=has_local_mcp,
                local_mcp_count=mcp_count,
                prompt_len_before=len(prompt1),
                prompt_len_after=new_len,
                caps_stripped=caps_stripped,
                rewritten=changed,
            )
            self.write_state_snapshot()
            return new_payload, changed

        # Case B: Req Frame 3 (`f1007.f1`) — apply exact Frame-1 decision consistently
        prompt3 = get_str_at_path(payload, PATH_REQ3_PROMPT)
        if prompt3 is not None and state.frame1_seen and not state.frame3_applied:
            state.frame3_applied = True
            if state.action not in ("inject", "strip_raw"):
                return payload, False
            def _xform3(raw_b: bytes) -> bytes:
                return self._apply_prompt_action(raw_b.decode("utf-8"), state.action).encode("utf-8")
            new_payload, changed = rewrite_bytes_at_path(payload, PATH_REQ3_PROMPT, _xform3)
            new_len = len(self._apply_prompt_action(prompt3, state.action)) if changed else len(prompt3)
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
        if conv is not None:
            if conv.needs_reanchor:
                return "inject", "needs_reanchor", True
            if self.config.reanchor_turns > 0 and conv.turns_since_anchor >= self.config.reanchor_turns:
                return "inject", "periodic_reanchor", True

        return "pass", "smart_skip", False

    def _record_request_on_conv(
        self, conv_id: str, action: str, reason: str, anchored: bool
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
            cid = (
                get_str_at_path(payload, PATH_RESP_EARLY_CONV_ID)
                or get_str_at_path(payload, PATH_RESP_CHUNK_CONV_ID)
                or ""
            )
            if cid:
                state.conv_id = cid
                if state.frame1_seen:
                    self._record_request_on_conv(
                        cid, state.action, state.reason, state.anchored_on_req
                    )
                    self.write_state_snapshot()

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
            if any(m in sanitized.lower() for m in COMPACTION_MARKERS):
                state.saw_compaction = True

        # Check top-level f1003.f1.f9 == 1 (final response chunk)
        final_flag = get_varint_at_path(payload, PATH_RESP_CHUNK_FINAL)
        if final_flag == 1:
            self.finalize_response_observation(state)

    def finalize_response_observation(self, state: FlowDecision) -> None:
        if state.resp_finalized:
            return
        state.resp_finalized = True
        if not state.conv_id:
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

        if reanchor_reason:
            self.counters["reanchors_armed"] += 1
            self.log_event(
                "reanchor_armed",
                flow_id=state.flow_id,
                conv_id=state.conv_id,
                reason=reanchor_reason,
                saw_local_mcp=state.saw_local_mcp,
                saw_native_fallback=state.saw_native_fallback,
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
    """Optionally strips capability IDs from RegisterDevice requests, 100% fail-safe."""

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
                new_payload, hits = strip_caps_recursive(decompressed, self.engine.config.strip_caps)
                if hits:
                    self.engine.log_event("register_device_strip", flow_id=self.flow_id, caps_stripped=hits)
                    out.extend(encode_grpc_frame(new_payload, compressed=(flag == 1)))
                else:
                    out.extend(raw_frame)
            except Exception as exc:
                self.engine.counters["errors"] += 1
                self.engine.log_event("error", stage="register_device", flow_id=self.flow_id, err=type(exc).__name__)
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

        engine.log_event("mihomo_reattach", evicted=evicted, delay_ms=delay_ms)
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
        self.engine.write_state_snapshot()

    def running(self) -> None:
        if self._reattach_started:
            return
        self._reattach_started = True
        threading.Thread(
            target=reattach_mihomo_bridge,
            args=(self.engine, None, 1.5),
            name="mihomo-reattach",
            daemon=True,
        ).start()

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

    def requestheaders(self, flow: Any) -> None:
        host = flow.request.pretty_host
        if host not in TARGET_HOSTS:
            return
        if flow.request.path == PROCESS_QUERY_PATH:
            fid = self.engine.next_flow_id()
            state = FlowDecision(flow_id=fid)
            flow.metadata["bridge_state"] = state
            # Strip content-length in case a client ever sends one before frame rewrite
            flow.request.headers.pop("content-length", None)
            flow.request.stream = ProcessQueryRequestFramer(self.engine, state)
        elif flow.request.path == REGISTER_DEVICE_PATH and self.engine.config.strip_caps and self.engine.config.mode != "observe":
            fid = self.engine.next_flow_id()
            flow.request.headers.pop("content-length", None)
            flow.request.stream = RegisterDeviceRequestFramer(self.engine, fid)
        else:
            # Zero buffering on all other target RPCs (e.g. ExecuteRemoteTools bidi streams!)
            flow.request.stream = True

    def responseheaders(self, flow: Any) -> None:
        host = flow.request.pretty_host
        if host not in TARGET_HOSTS or not flow.response:
            return
        state = flow.metadata.get("bridge_state")
        if state is not None and flow.request.path == PROCESS_QUERY_PATH:
            flow.response.stream = ProcessQueryResponseObserver(self.engine, state)
        else:
            flow.response.stream = True

    def response(self, flow: Any) -> None:
        state = flow.metadata.get("bridge_state")
        if state is None or not flow.response:
            return
        self.engine.finalize_response_observation(state)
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
    state_path = DEFAULT_STATE_PATH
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
