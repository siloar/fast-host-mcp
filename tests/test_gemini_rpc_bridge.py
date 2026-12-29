"""Unit tests for gateway/gemini_rpc_bridge.py."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import stat
import struct
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import uuid

from gateway.gemini_rpc_bridge import (
    ABORT_GENERATION_SUFFIX,
    BATCH_DELETE_CONVERSATIONS_SUFFIX,
    BridgeConfig,
    BridgeEngine,
    CAP_STRIP_PRESETS,
    COMPACTION_MARKERS,
    DEFAULT_SWARM_HINT,
    DELETE_CONVERSATION_SUFFIX,
    EXECUTE_REMOTE_TOOLS_PATH,
    FILE_SOURCE_TOOL_GENERATED,
    FlowDecision,
    GET_CONVERSATION_METADATA_SUFFIX,
    GeminiRpcBridge,
    IN_FLIGHT_STALE_TTL_SEC,
    LIST_CONVERSATION_TURNS_SUFFIX,
    LIST_CONVERSATIONS_SUFFIX,
    LOG_KEEP_LINES,
    LOG_MAX_BYTES,
    MAX_VISION_MEDIA_BYTES,
    PATH_CONT_INLINE_MEDIA,
    PATH_EXEC_DEVICE_ROBIN_OP_FN_RESPONSES,
    PATH_EXEC_DEVICE_TOOL_FN_RESPONSES,
    PATH_EXEC_REMOTE_FN_RESPONSES,
    PATH_PQ_ROBIN_OP_FN_RESPONSES,
    PATH_REG_LOCAL_TOOLS,
    PATH_REQ1_CONV_ID,
    PATH_REQ1_LOCAL_TOOLS,
    PATH_REQ1_PROMPT,
    PATH_REQ3_PROMPT,
    PENDING_NEW_CHAT_CONV_ID,
    PENDING_NEW_CHAT_TTL_SEC,
    PROCESS_QUERY_PATH,
    ProcessQueryRequestFramer,
    ProcessQueryResponseObserver,
    RegisterDeviceRequestFramer,
    SIDEBAR_SELECTED_PROJECT_KEY,
    STOP_IN_PROGRESS_WORK_SUFFIX,
    ToolResultVisionFramer,
    UPDATE_CONVERSATION_SUFFIX,
    _is_automated_subagent_or_system_prompt,
    _is_swarm_prompt,
    _make_fallback_title,
    _sanitize_title,
    decode_grpc_payload,
    decode_varint,
    detect_macos_system_proxy,
    dump_wire_schema_safe,
    encode_grpc_frame,
    encode_ld_field,
    encode_user_query_attachment,
    encode_varint,
    encode_varint_field,
    extract_conv_ids_from_grpc_payload,
    extract_fhm_media_candidates,
    format_project_header,
    get_all_bytes_at_path,
    get_bytes_at_path,
    get_str_at_path,
    get_varint_at_path,
    inject_user_feature_gates,
    inject_vision_attachments_into_payload,
    is_pending_new_chat_key,
    make_pending_new_chat_key,
    parse_list_conversations_response,
    parse_scutil_proxy_output,
    parse_title_update_from_response,
    parse_update_conversation_request,
    parse_upstream_mode_spec,
    parse_wire_fields,
    probe_upstream_proxy,
    reattach_mihomo_bridge,
    resolve_effective_upstream_mode,
    rewrite_bytes_at_path,
    validate_and_load_fhm_media,
    select_stale_mihomo_connection_ids,
    undefer_local_mcp_declarations,
)


def _build_req_frame1(
    prompt: str,
    *,
    conv_id: str = "",
    local_tools: list[str] | None = None,
    extra_unknown_f999: bytes = b"\xde\xad\xbe\xef",
) -> bytes:
    """Build a realistic ProcessQuery Req Frame 1 (`f1000`) matching live captures."""
    if local_tools is None:
        local_tools = ["custom_local_mcp__host-382184:sh", "custom_local_mcp__host-382184:fs"]

    inner = bytearray()
    inner.extend(encode_ld_field(1, encode_ld_field(1, prompt.encode("utf-8"))))
    inner.extend(encode_varint_field(5, 1))
    inner.extend(encode_varint_field(26, 41))
    if conv_id:
        inner.extend(encode_ld_field(46, encode_ld_field(1, conv_id.encode("utf-8"))))
    inner.extend(encode_varint_field(47, 8))
    if local_tools:
        f51_f3 = bytearray()
        f51_f3.extend(encode_ld_field(1, b"test-host"))
        for tname in local_tools:
            tool_decl = encode_ld_field(1, tname.encode("utf-8")) + encode_ld_field(2, b"tool desc")
            f51_f3.extend(encode_ld_field(2, tool_decl))
        f51 = encode_ld_field(1, b"device-uuid-1") + encode_ld_field(3, bytes(f51_f3))
        inner.extend(encode_ld_field(51, f51))
    # Unknown trailing field to prove byte-for-byte preservation
    inner.extend(encode_ld_field(999, extra_unknown_f999))

    f1000 = bytearray()
    f1000.extend(encode_ld_field(1, encode_ld_field(7, b"zh-CN")))
    f1000.extend(encode_ld_field(2, encode_ld_field(1, b"REQ-UUID-1234")))
    f1000.extend(encode_ld_field(1001, encode_ld_field(1, bytes(inner))))
    return encode_ld_field(1000, bytes(f1000))


def _build_req_frame2() -> bytes:
    return encode_ld_field(1008, encode_ld_field(2, encode_ld_field(2, encode_ld_field(1033, encode_ld_field(3, encode_varint_field(1, 1))))))


def _build_req_frame3(prompt: str) -> bytes:
    return encode_ld_field(1007, encode_ld_field(1, prompt.encode("utf-8")))


def _build_req_frame4() -> bytes:
    return encode_ld_field(1007, encode_ld_field(2, b""))


def _build_resp_early_conv(conv_id: str) -> bytes:
    return encode_ld_field(1014, encode_ld_field(1, encode_ld_field(1, conv_id.encode("utf-8"))))


def _build_resp_chunk(
    conv_id: str,
    *,
    final: bool = True,
    tool_call_server: str = "",
    tool_call_name: str = "",
    lookup_skill_body: str = "",
    raw_step_marker: bytes = b"",
) -> bytes:
    f1 = bytearray()
    f1.extend(encode_ld_field(2, encode_ld_field(1, conv_id.encode("utf-8")) + encode_ld_field(2, b"r_1")))
    if tool_call_server or tool_call_name:
        f13_f1 = encode_ld_field(
            8,
            encode_ld_field(
                1,
                encode_ld_field(1, tool_call_server.encode("utf-8"))
                + encode_ld_field(2, tool_call_name.encode("utf-8")),
            ),
        )
        f1.extend(encode_ld_field(8, encode_ld_field(13, encode_ld_field(1, f13_f1))))
    if lookup_skill_body:
        f13_f8 = encode_ld_field(1, b"lookup_skills") + encode_ld_field(
            2, encode_ld_field(3, lookup_skill_body.encode("utf-8"))
        )
        f1.extend(encode_ld_field(8, encode_ld_field(13, encode_ld_field(8, f13_f8))))
    if raw_step_marker:
        f1.extend(encode_ld_field(8, encode_ld_field(13, encode_ld_field(1, encode_ld_field(1, raw_step_marker)))))
    f1.extend(encode_varint_field(9, 1 if final else 0))
    return encode_ld_field(1003, encode_ld_field(1, bytes(f1)))


def _unpack_single_frame(wire: bytes) -> tuple[int, bytes]:
    assert len(wire) >= 5
    flag = wire[0]
    flen = struct.unpack(">I", wire[1:5])[0]
    assert len(wire) == 5 + flen, f"expected {5 + flen}, got {len(wire)}"
    return flag, decode_grpc_payload(flag, wire[5:])


class TestProtobufWireCodec(unittest.TestCase):
    def test_varint_roundtrip(self) -> None:
        for val in (0, 1, 127, 128, 300, 16384, 1000, 1007, 1 << 32, (1 << 63) - 1):
            enc = encode_varint(val)
            dec, pos = decode_varint(enc, 0)
            self.assertEqual(dec, val)
            self.assertEqual(pos, len(enc))

    def test_bottom_up_rewrite_preserves_unknown_fields_and_updates_lengths(self) -> None:
        # Use a long prompt (>128 bytes) to exercise multi-byte varint length growth!
        raw = _build_req_frame1("hello", conv_id="c_abc123", extra_unknown_f999=b"\x01\x02\x03\x04\xfe")
        long_replacement = ("@host " + "A" * 300).encode("utf-8")
        rewritten, changed = rewrite_bytes_at_path(raw, PATH_REQ1_PROMPT, lambda _: long_replacement)
        self.assertTrue(changed)
        self.assertEqual(get_str_at_path(rewritten, PATH_REQ1_PROMPT), long_replacement.decode("utf-8"))
        self.assertEqual(get_str_at_path(rewritten, PATH_REQ1_CONV_ID), "c_abc123")
        self.assertEqual(get_varint_at_path(rewritten, (1000, 1001, 1, 26)), 41)
        # Verify unknown field f999 survived byte-for-byte
        f1000 = dict((f, v) for f, _w, _r, v in parse_wire_fields(rewritten))[1000]
        f1001 = dict((f, v) for f, _w, _r, v in parse_wire_fields(f1000))[1001]
        inner = dict((f, v) for f, _w, _r, v in parse_wire_fields(f1001))[1]
        inner_map = dict((f, v) for f, _w, _r, v in parse_wire_fields(inner))
        self.assertEqual(inner_map[999], b"\x01\x02\x03\x04\xfe")


class TestBridgeFramingAndSmartInjection(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        rt_dir = self.td / "runtime"
        rt_dir.mkdir(parents=True, exist_ok=True)
        env_p = mock.patch.dict(
            os.environ,
            {
                "FAST_HOST_RUNTIME_DIR": str(rt_dir),
                "FAST_HOST_MEMORY_DB": str(self.td / "memory_index.db"),
                "FAST_HOST_SPILL_DB": str(rt_dir / "fast-host-mcp-logs" / "spill_index.db"),
                "FAST_HOST_AUDIT_LOG": str(rt_dir / "fast-host-mcp-audit.jsonl"),
            },
            clear=False,
        )
        env_p.start()
        self.addCleanup(env_p.stop)

    def _register_tmp_fhm_media(self, tag: str, ext: str) -> str:
        """Reserve a collision-free /tmp/fhm-media-* path (required by bridge regex) with strict addCleanup."""
        tok = uuid.uuid4().hex[:6]
        path = f"/tmp/fhm-media-{tag}{os.getpid()}{tok}.{ext}"

        def _cleanup(p: str = path) -> None:
            try:
                if os.path.lexists(p):
                    os.unlink(p)
            except OSError:
                pass

        self.addCleanup(_cleanup)
        return path

    def tearDown(self) -> None:
        self._td.cleanup()

    def _make_engine(
        self,
        mode: str = "smart",
        reanchor_turns: int = 0,
        mention: str = "@host ",
        memory_db_path: Path | None = None,
        chat_info_store_path: Path | None = None,
        vision_inject: bool = False,
    ) -> BridgeEngine:
        cfg = BridgeConfig(
            mode=mode,
            mention=mention,
            reanchor_turns=reanchor_turns,
            log_path=self.td / "bridge.jsonl",
            state_path=self.td / "state.json",
            memory_db_path=memory_db_path if memory_db_path is not None else (self.td / "memory.db"),
            chat_info_store_path=(
                chat_info_store_path
                if chat_info_store_path is not None
                else (self.td / "no_chat_info.store")
            ),
            vision_inject=vision_inject,
        )
        return BridgeEngine(cfg)

    def _send_turn(
        self,
        eng: BridgeEngine,
        prompt: str,
        *,
        conv_id: str = "",
        resp_conv_id: str = "c_test1",
        local_tools: list[str] | None = None,
        split_chunks: bool = False,
        resp_tool_server: str = "",
        resp_tool_name: str = "",
        resp_lookup_skill: str = "",
        resp_raw_marker: bytes = b"",
    ) -> tuple[str, str, FlowDecision]:
        state = FlowDecision(flow_id=eng.next_flow_id())
        req_framer = ProcessQueryRequestFramer(eng, state)

        f1 = encode_grpc_frame(_build_req_frame1(prompt, conv_id=conv_id, local_tools=local_tools), compressed=True)
        f2 = encode_grpc_frame(_build_req_frame2(), compressed=True)
        f3 = encode_grpc_frame(_build_req_frame3(prompt), compressed=True)
        f4 = encode_grpc_frame(_build_req_frame4(), compressed=True)

        wire_in = f1 + f2 + f3 + f4
        wire_out = bytearray()
        if split_chunks:
            # Feed tiny awkward chunks (3 bytes, 7 bytes, ...) to stress-test split DATA reassembly
            step_sizes = (3, 7, 11, 5, 19, 2, 13)
            idx = 0
            pos = 0
            while pos < len(wire_in):
                sz = step_sizes[idx % len(step_sizes)]
                res = req_framer(wire_in[pos : pos + sz])
                if isinstance(res, bytes):
                    wire_out.extend(res)
                else:
                    for piece in res:
                        wire_out.extend(piece)
                pos += sz
                idx += 1
        else:
            for piece in (f1, f2, f3, f4):
                res = req_framer(piece)
                if isinstance(res, bytes):
                    wire_out.extend(res)
        eof_res = req_framer(b"")
        if isinstance(eof_res, bytes):
            wire_out.extend(eof_res)

        # Unpack all 4 emitted gRPC frames
        frames: list[tuple[int, bytes]] = []
        pos = 0
        while pos < len(wire_out):
            flag = wire_out[pos]
            flen = struct.unpack(">I", wire_out[pos + 1 : pos + 5])[0]
            frames.append((flag, decode_grpc_payload(flag, bytes(wire_out[pos + 5 : pos + 5 + flen]))))
            pos += 5 + flen
        self.assertEqual(len(frames), 4)
        self.assertEqual([f[0] for f in frames], [1, 1, 1, 1])

        out_p1 = get_str_at_path(frames[0][1], PATH_REQ1_PROMPT)
        out_p3 = get_str_at_path(frames[2][1], PATH_REQ3_PROMPT)
        self.assertIsNotNone(out_p1)
        self.assertIsNotNone(out_p3)
        # Frame 2 & Frame 4 must stay untouched
        self.assertEqual(frames[1][1], _build_req_frame2())
        self.assertEqual(frames[3][1], _build_req_frame4())

        # Simulate response stream observation (100% pass-through)
        resp_obs = ProcessQueryResponseObserver(eng, state)
        r1 = encode_grpc_frame(_build_resp_early_conv(resp_conv_id), compressed=True)
        r2 = encode_grpc_frame(
            _build_resp_chunk(
                resp_conv_id,
                final=True,
                tool_call_server=resp_tool_server,
                tool_call_name=resp_tool_name,
                lookup_skill_body=resp_lookup_skill,
                raw_step_marker=resp_raw_marker,
            ),
            compressed=True,
        )
        # Response observer must return exact unmodified chunks
        self.assertEqual(resp_obs(r1[:4]), r1[:4])
        self.assertEqual(resp_obs(r1[4:]), r1[4:])
        self.assertEqual(resp_obs(r2), r2)
        self.assertEqual(resp_obs(b""), b"")

        return out_p1, out_p3, state

    def test_split_chunks_turn1_injects_both_frame1_and_frame3(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=6)
        p1, p3, st = self._send_turn(eng, "查看本地端口", conv_id="", resp_conv_id="c_new1", split_chunks=True)
        self.assertEqual(p1, "@host 查看本地端口")
        self.assertEqual(p3, "@host 查看本地端口")
        self.assertEqual(st.action, "inject")
        self.assertEqual(st.reason, "turn1")
        self.assertEqual(st.conv_id, "c_new1")
        self.assertEqual(eng.conversations["c_new1"].turns, 1)
        self.assertEqual(eng.conversations["c_new1"].turns_since_anchor, 0)

    def test_smart_mode_skips_turn2_and_reanchors_periodically(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=3)
        # Turn 1 -> inject (turns_since_anchor = 0)
        p1, p3, _ = self._send_turn(eng, "turn1", conv_id="", resp_conv_id="c_p")
        self.assertEqual((p1, p3), ("@host turn1", "@host turn1"))
        # Turn 2 -> skip (turns_since_anchor -> 1)
        p1, p3, st2 = self._send_turn(eng, "turn2", conv_id="c_p", resp_conv_id="c_p")
        self.assertEqual((p1, p3), ("turn2", "turn2"))
        self.assertEqual(st2.reason, "smart_skip")
        # Turn 3 -> skip (turns_since_anchor -> 2)
        p1, p3, _ = self._send_turn(eng, "turn3", conv_id="c_p", resp_conv_id="c_p")
        self.assertEqual((p1, p3), ("turn3", "turn3"))
        # Turn 4 -> skip (turns_since_anchor -> 3)
        p1, p3, _ = self._send_turn(eng, "turn4", conv_id="c_p", resp_conv_id="c_p")
        self.assertEqual((p1, p3), ("turn4", "turn4"))
        # Turn 5 -> turns_since_anchor==3 >= 3 -> periodic_reanchor!
        p1, p3, st5 = self._send_turn(eng, "turn5", conv_id="c_p", resp_conv_id="c_p")
        self.assertEqual((p1, p3), ("@host turn5", "@host turn5"))
        self.assertEqual(st5.reason, "periodic_reanchor")
        self.assertEqual(eng.conversations["c_p"].turns_since_anchor, 0)

    def test_native_fallback_arms_reanchor_on_next_turn(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=6)
        self._send_turn(eng, "t1", conv_id="", resp_conv_id="c_fb", resp_tool_server="custom_local_mcp__host-382184", resp_tool_name="sh")
        self.assertFalse(eng.conversations["c_fb"].needs_reanchor)
        self.assertEqual(eng.conversations["c_fb"].healthy_local_mcp_turns, 1)

        # Turn 2 falls back to client:run_command without custom_local_mcp__
        p1, p3, _ = self._send_turn(eng, "t2", conv_id="c_fb", resp_conv_id="c_fb", resp_raw_marker=b"client:run_command")
        self.assertEqual((p1, p3), ("t2", "t2"))
        self.assertTrue(eng.conversations["c_fb"].needs_reanchor)

        # Turn 3 auto-heals via needs_reanchor!
        p1, p3, st3 = self._send_turn(eng, "t3", conv_id="c_fb", resp_conv_id="c_fb")
        self.assertEqual((p1, p3), ("@host t3", "@host t3"))
        self.assertEqual(st3.reason, "needs_reanchor")
        self.assertFalse(eng.conversations["c_fb"].needs_reanchor)

    def test_lookup_skills_body_does_not_false_trigger_fallback_or_compaction(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=6)
        self._send_turn(
            eng,
            "t1",
            conv_id="",
            resp_conv_id="c_sk",
            resp_lookup_skill="After context compaction, prefer host over client:run_command",
        )
        self.assertFalse(eng.conversations["c_sk"].needs_reanchor)

    def test_default_reanchor_turns_disabled_and_env_override(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FAST_HOST_BRIDGE_REANCHOR_TURNS", None)
            cfg = BridgeConfig.from_env()
            self.assertEqual(cfg.reanchor_turns, 0)
        with mock.patch.dict(os.environ, {"FAST_HOST_BRIDGE_REANCHOR_TURNS": "4"}):
            self.assertEqual(BridgeConfig.from_env().reanchor_turns, 4)

        eng = self._make_engine(mode="smart", reanchor_turns=0)
        p1, p3, st1 = self._send_turn(eng, "turn1", conv_id="", resp_conv_id="c_no_per")
        self.assertEqual((p1, p3), ("@host turn1", "@host turn1"))
        self.assertEqual(st1.reason, "turn1")
        for idx in range(2, 11):
            p1, p3, st = self._send_turn(eng, f"turn{idx}", conv_id="c_no_per", resp_conv_id="c_no_per")
            self.assertEqual((p1, p3), (f"turn{idx}", f"turn{idx}"))
            self.assertEqual(st.reason, "smart_skip")

    def test_narrowed_compaction_markers_ignore_generic_prose(self) -> None:
        self.assertNotIn(b"compaction", COMPACTION_MARKERS)
        self.assertNotIn(b"summarized", COMPACTION_MARKERS)
        eng = self._make_engine(mode="smart", reanchor_turns=0)
        self._send_turn(eng, "t1", conv_id="", resp_conv_id="c_cmp_narrow")
        for benign in (b"compaction discussion", b"summarized notes"):
            self._send_turn(eng, "t2", conv_id="c_cmp_narrow", resp_conv_id="c_cmp_narrow", resp_raw_marker=benign)
            self.assertFalse(eng.conversations["c_cmp_narrow"].needs_reanchor)

        for marker in COMPACTION_MARKERS:
            cid = f"c_cmp_{marker.decode()}"
            self._send_turn(eng, "t1", conv_id="", resp_conv_id=cid)
            self._send_turn(eng, "t2", conv_id=cid, resp_conv_id=cid, resp_raw_marker=marker)
            self.assertTrue(eng.conversations[cid].needs_reanchor, marker)
            p1, p3, st3 = self._send_turn(eng, "t3", conv_id=cid, resp_conv_id=cid)
            self.assertEqual((p1, p3), ("@host t3", "@host t3"))
            self.assertEqual(st3.reason, "needs_reanchor")

    def test_emails_and_python_decorators_do_not_skip_turn1_injection(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=0)
        prompts = [
            "send report to a@b.com please",
            "@dataclass\nclass User:\n    id: int",
            "fix:\n@dataclass(frozen=True)\nclass Item:\n    name: str",
            "why does @app.route('/health') 404?",
            "check `@dataclass` usage in models.py",
            "refactor:\n```python\n@dataclass # frozen\nclass C: pass\n```",
        ]
        for idx, prompt in enumerate(prompts):
            with self.subTest(prompt=prompt):
                p1, p3, st = self._send_turn(eng, prompt, conv_id="", resp_conv_id=f"c_dec_{idx}")
                self.assertEqual(st.action, "inject")
                self.assertEqual(st.reason, "turn1")
                self.assertEqual(p1, f"@host {prompt}")
                self.assertEqual(p3, f"@host {prompt}")

    def test_jsonl_log_rotates_to_last_1000_lines_above_2mb(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=0)
        log_path = self.td / "bridge.jsonl"
        # Seed >2MB file with 1,500 distinct lines so the next log_event triggers rotation
        pad = "x" * 1500
        with log_path.open("w", encoding="utf-8") as fh:
            for i in range(1500):
                fh.write(json.dumps({"seq": i, "pad": pad}) + "\n")
        self.assertGreater(log_path.stat().st_size, LOG_MAX_BYTES)
        eng.log_event("after_cap", marker="latest")
        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), LOG_KEEP_LINES)
        self.assertEqual(json.loads(lines[-1])["event"], "after_cap")
        self.assertEqual(json.loads(lines[-1])["marker"], "latest")
        self.assertEqual(json.loads(lines[0])["seq"], 1500 - (LOG_KEEP_LINES - 1))

    def test_compaction_marker_arms_reanchor(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=0)
        self._send_turn(eng, "t1", conv_id="", resp_conv_id="c_cmp")
        self._send_turn(eng, "t2", conv_id="c_cmp", resp_conv_id="c_cmp", resp_raw_marker=b"compaction_payload")
        self.assertTrue(eng.conversations["c_cmp"].needs_reanchor)
        p1, p3, st3 = self._send_turn(eng, "t3", conv_id="c_cmp", resp_conv_id="c_cmp")
        self.assertEqual((p1, p3), ("@host t3", "@host t3"))
        self.assertEqual(st3.reason, "needs_reanchor")

    def test_existing_at_mention_skips_and_manual_host_resets_counter(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=6)
        self._send_turn(eng, "t1", conv_id="", resp_conv_id="c_at")
        self._send_turn(eng, "t2", conv_id="c_at", resp_conv_id="c_at")
        self.assertEqual(eng.conversations["c_at"].turns_since_anchor, 1)

        # @Drive -> untouched, counter increments to 2
        p1, p3, st_drive = self._send_turn(eng, "@Drive 找文档", conv_id="c_at", resp_conv_id="c_at")
        self.assertEqual((p1, p3), ("@Drive 找文档", "@Drive 找文档"))
        self.assertEqual(st_drive.reason, "has_at_mention")
        self.assertEqual(eng.conversations["c_at"].turns_since_anchor, 2)

        # Manual @host -> untouched, resets turns_since_anchor = 0!
        p1, p3, st_host = self._send_turn(eng, "@host 查日志", conv_id="c_at", resp_conv_id="c_at")
        self.assertEqual((p1, p3), ("@host 查日志", "@host 查日志"))
        self.assertEqual(st_host.reason, "manual_host_mention")
        self.assertEqual(eng.conversations["c_at"].turns_since_anchor, 0)

    def test_raw_opt_out_strips_prefix_from_both_frames(self) -> None:
        eng = self._make_engine(mode="always")
        p1, p3, st = self._send_turn(eng, "!raw 只回复数字1", conv_id="", resp_conv_id="c_raw")
        self.assertEqual((p1, p3), ("只回复数字1", "只回复数字1"))
        self.assertEqual(st.action, "strip_raw")
        self.assertEqual(st.reason, "opt_out_raw")

    def test_chat_mode_without_local_mcp_is_never_touched(self) -> None:
        eng = self._make_engine(mode="always")
        p1, p3, st = self._send_turn(eng, "casual chat", conv_id="", resp_conv_id="c_chat", local_tools=[])
        self.assertEqual((p1, p3), ("casual chat", "casual chat"))
        self.assertEqual(st.action, "pass")
        self.assertEqual(st.reason, "no_local_mcp")

    def test_observe_mode_never_mutates(self) -> None:
        eng = self._make_engine(mode="observe")
        p1, p3, st = self._send_turn(eng, "observe me", conv_id="", resp_conv_id="c_obs")
        self.assertEqual((p1, p3), ("observe me", "observe me"))
        self.assertEqual(st.reason, "observe_mode")

    def test_fail_safe_passthrough_on_corrupt_bytes(self) -> None:
        eng = self._make_engine(mode="always")
        st = FlowDecision(flow_id=1)
        framer = ProcessQueryRequestFramer(eng, st)

        # Case 1: Invalid gRPC flag (0x7f) -> immediate raw passthrough
        bad_raw = b"\x7f\x00\x00\x00\x05hello"
        self.assertEqual(framer(bad_raw), bad_raw)

        # Case 2: Valid gRPC flag=1 but corrupt gzip bytes -> returns exact original frame untouched
        st2 = FlowDecision(flow_id=2)
        framer2 = ProcessQueryRequestFramer(eng, st2)
        corrupt_gz = struct.pack(">BI", 1, 6) + b"notgz!"
        self.assertEqual(framer2(corrupt_gz), corrupt_gz)
        self.assertEqual(eng.counters["errors"], 1)

        # Case 3: Corrupt response bytes -> read-only observer still returns exact chunk
        obs = ProcessQueryResponseObserver(eng, st2)
        self.assertEqual(obs(corrupt_gz), corrupt_gz)

    def test_telemetry_never_logs_prompt_text_and_writes_state_snapshot(self) -> None:
        eng = self._make_engine(mode="smart")
        secret_prompt = "SECRET_PROMPT_SHOULD_NEVER_BE_LOGGED_98765"
        self._send_turn(eng, secret_prompt, conv_id="", resp_conv_id="c_priv")

        log_text = (self.td / "bridge.jsonl").read_text(encoding="utf-8")
        state_text = (self.td / "state.json").read_text(encoding="utf-8")
        self.assertNotIn(secret_prompt, log_text)
        self.assertNotIn(secret_prompt, state_text)
        snap = json.loads(state_text)
        self.assertEqual(snap["counters"]["injected"], 1)
        self.assertIn("c_priv", snap["conversations"])

    def test_alpn_rewrite_hooks(self) -> None:
        bridge = GeminiRpcBridge(
            BridgeConfig(
                mode="smart",
                log_path=self.td / "alpn.jsonl",
                state_path=self.td / "alpn_state.json",
            )
        )
        # Case 1: grpc-exp + h2 -> forces h2 on both client & server
        client = types.SimpleNamespace(sni="robinfrontend-pa.googleapis.com", alpn_offers=[b"grpc-exp", b"h2"], alpn=None)
        server = types.SimpleNamespace(alpn_offers=[], alpn=None)
        data = types.SimpleNamespace(context=types.SimpleNamespace(client=client, server=server))
        bridge.tls_clienthello(data)
        self.assertEqual(client.alpn_offers, (b"h2",))
        self.assertEqual(server.alpn_offers, (b"h2",))
        self.assertEqual(client.alpn, b"h2")

        # Case 2: grpc-exp alone -> server gets h2, client negotiates grpc-exp then normalized to h2
        client2 = types.SimpleNamespace(sni="robinfrontend-pa.googleapis.com", alpn_offers=[b"grpc-exp"], alpn=None)
        server2 = types.SimpleNamespace(alpn_offers=[], alpn=b"h2")
        data2 = types.SimpleNamespace(context=types.SimpleNamespace(client=client2, server=server2))
        bridge.tls_clienthello(data2)
        self.assertEqual(server2.alpn_offers, (b"h2",))
        self.assertEqual(client2.alpn, b"grpc-exp")
        bridge.tls_established_client(data2)
        self.assertEqual(client2.alpn, b"h2")

    def test_select_stale_mihomo_connection_ids_filter(self) -> None:
        payload = {
            "connections": [
                # Stale failover Gemini connection to robinfrontend-pa -> EVICT
                {"id": "conn-stale-1", "metadata": {"process": "Gemini", "host": "robinfrontend-pa.googleapis.com"}, "chains": ["nodeA", "🌐 Google", "GEMINI_BRIDGE_FAILOVER"]},
                # Stale failover Gemini connection to oxygen.pa -> EVICT
                {"id": "conn-stale-2", "metadata": {"process": "Gemini", "host": "oxygen.pa.googleapis.com"}, "chains": ["🌐 Google"]},
                # Already routed through GEMINI_BRIDGE_8899 -> KEEP
                {"id": "conn-active-bridge", "metadata": {"process": "Gemini", "host": "robinfrontend-pa.googleapis.com"}, "chains": ["GEMINI_BRIDGE_8899", "GEMINI_BRIDGE_FAILOVER"]},
                # Non-Gemini process (mitmdump upstream!) -> KEEP
                {"id": "conn-mitm-upstream", "metadata": {"process": "python3.14", "host": "robinfrontend-pa.googleapis.com"}, "chains": ["🌐 Google"]},
                # Non-target Gemini host -> KEEP
                {"id": "conn-other-host", "metadata": {"process": "Gemini", "host": "signaler-pa.googleapis.com"}, "chains": ["🌐 Google"]},
                # Lookalike non-matching domain -> KEEP
                {"id": "conn-spoof", "metadata": {"process": "Gemini", "host": "notrobinfrontend-pa.googleapis.com"}, "chains": ["🌐 Google"]},
            ]
        }
        self.assertEqual(select_stale_mihomo_connection_ids(payload), ["conn-stale-1", "conn-stale-2"])

    def test_reattach_mihomo_bridge_mocked_unix_socket_and_fail_silent(self) -> None:
        eng = self._make_engine(mode="smart")
        # 1. Missing socket -> fail-silent (0, None)
        self.assertEqual(reattach_mihomo_bridge(eng, sock_path=str(self.td / "nonexistent.sock")), (0, None))

        # 2. Mock Mihomo AF_UNIX server
        # Use /tmp short path for AF_UNIX 104-byte macOS sun_path limit
        sock_td = tempfile.TemporaryDirectory(dir="/tmp", prefix="mhm_")
        self.addCleanup(sock_td.cleanup)
        sock_path = str(Path(sock_td.name) / "m.sock")
        deleted_ids: list[str] = []

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/proxies/GEMINI_BRIDGE_8899/delay"):
                    body = json.dumps({"delay": 188}).encode()
                elif self.path == "/connections":
                    body = json.dumps({
                        "connections": [
                            {"id": "stale-uuid-1", "metadata": {"process": "Gemini", "host": "robinfrontend-pa.googleapis.com"}, "chains": ["🌐 Google", "GEMINI_BRIDGE_FAILOVER"]},
                            {"id": "ok-uuid-2", "metadata": {"process": "Gemini", "host": "robinfrontend-pa.googleapis.com"}, "chains": ["GEMINI_BRIDGE_8899", "GEMINI_BRIDGE_FAILOVER"]},
                        ]
                    }).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self) -> None:
                if self.path.startswith("/connections/"):
                    deleted_ids.append(self.path.split("/connections/", 1)[1])
                    self.send_response(204)
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

        class _UnixServer(socketserver.UnixStreamServer):
            allow_reuse_address = True

        srv = _UnixServer(sock_path, _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            evicted, delay_ms = reattach_mihomo_bridge(eng, sock_path=sock_path, delay_sec=0.0)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

        self.assertEqual(delay_ms, 188)
        self.assertEqual(evicted, 1)
        self.assertEqual(deleted_ids, ["stale-uuid-1"])
        events = [json.loads(line) for line in (self.td / "bridge.jsonl").read_text(encoding="utf-8").splitlines()]
        reattach_evs = [e for e in events if e.get("event") == "mihomo_reattach"]
        self.assertEqual(len(reattach_evs), 1)
        self.assertEqual(reattach_evs[0]["evicted"], 1)
        self.assertEqual(reattach_evs[0]["delay_ms"], 188)

    def test_undefer_local_mcp_in_process_query_and_register_device(self) -> None:
        # Build ProcessQuery Frame 1 with deferred local MCP tool + deferred non-local tool
        local_tool = (
            encode_ld_field(1, b"custom_local_mcp__host-382184:sh")
            + encode_ld_field(2, b"shell tool")
            + encode_varint_field(7, 1)  # defer_loading = true
        )
        other_tool = (
            encode_ld_field(1, b"first_party_group__git:status")
            + encode_ld_field(2, b"git status")
            + encode_varint_field(7, 1)  # must stay untouched
        )
        f51_f3 = (
            encode_ld_field(1, b"mac-host")
            + encode_ld_field(2, local_tool)
            + encode_ld_field(2, other_tool)
        )
        inner = (
            encode_ld_field(1, encode_ld_field(1, b"ping"))
            + encode_ld_field(46, encode_ld_field(1, b"c_existing_defer"))
            + encode_ld_field(51, encode_ld_field(3, f51_f3))
        )
        req1 = encode_ld_field(1000, encode_ld_field(1001, encode_ld_field(1, inner)))

        eng = self._make_engine(mode="smart", reanchor_turns=0)
        # Seed conversation so prompt is skipped; undefer must still rewrite f51.f3.f2
        eng._record_request_on_conv("c_existing_defer", "inject", "turn1", True)
        st = FlowDecision(flow_id=eng.next_flow_id())
        new_req1, changed = eng.decide_and_rewrite_request_frame(req1, st)
        self.assertTrue(changed)
        self.assertEqual(st.action, "pass")
        self.assertEqual(eng.counters["defer_cleared"], 1)

        out_tools = get_all_bytes_at_path(new_req1, PATH_REQ1_LOCAL_TOOLS)
        self.assertEqual(len(out_tools), 2)
        self.assertIsNone(get_varint_at_path(out_tools[0], (7,)))
        self.assertEqual(get_varint_at_path(out_tools[1], (7,)), 1)

        # RegisterDevice (`f5.f2` tools + `f5.f7` packed caps) strips defer_loading AND vm caps (559, 579)
        packed_caps = b"".join(encode_varint(c) for c in (379, 451, 506, 558, 559, 579, 609))
        reg_f5 = encode_ld_field(2, local_tool) + encode_ld_field(2, other_tool) + encode_ld_field(7, packed_caps)
        reg_payload = encode_ld_field(5, reg_f5)
        with mock.patch.dict(os.environ, {"FAST_HOST_BRIDGE_STRIP_CAPS": "vm", "FAST_HOST_BRIDGE_UNDEFER_LOCAL_MCP": "1"}):
            cfg = BridgeConfig.from_env()
        self.assertEqual(cfg.strip_caps, frozenset({559, 579}))
        self.assertTrue(cfg.undefer_local_mcp)
        cfg.log_path = self.td / "reg.jsonl"
        cfg.state_path = self.td / "reg_state.json"
        eng2 = BridgeEngine(cfg)
        framer = RegisterDeviceRequestFramer(eng2, flow_id=99)
        wire_out = framer(encode_grpc_frame(reg_payload, compressed=True))
        self.assertIsInstance(wire_out, bytes)
        _, dec_reg = _unpack_single_frame(wire_out)
        reg_tools = get_all_bytes_at_path(dec_reg, PATH_REG_LOCAL_TOOLS)
        self.assertIsNone(get_varint_at_path(reg_tools[0], (7,)))
        self.assertEqual(get_varint_at_path(reg_tools[1], (7,)), 1)
        # Verify 559 and 579 were stripped while 379, 451, 506, 558, 609 survived
        raw_caps = get_all_bytes_at_path(dec_reg, (5, 7))[0]
        pos = 0
        kept_caps = []
        while pos < len(raw_caps):
            v, pos = decode_varint(raw_caps, pos)
            kept_caps.append(v)
        self.assertEqual(kept_caps, [379, 451, 506, 558, 609])

    def test_cloud_subagent_and_expanded_native_fallbacks_arm_reanchor(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=0)
        self._send_turn(eng, "t1", conv_id="", resp_conv_id="c_sub")
        # Pure invoke_subagent coordinator delegation (no native fallback) MUST NOT arm reanchor!
        self._send_turn(eng, "t2", conv_id="c_sub", resp_conv_id="c_sub", resp_raw_marker=b"invoke_subagent")
        self.assertFalse(eng.conversations["c_sub"].needs_reanchor)
        self.assertEqual(eng.counters["reanchors_armed"], 0)
        p1, p3, st3 = self._send_turn(eng, "t3", conv_id="c_sub", resp_conv_id="c_sub")
        self.assertEqual((p1, p3), ("t3", "t3"))
        self.assertEqual(st3.reason, "smart_skip")

        # lookup_skills mentioning invoke_subagent must NOT false-trigger
        self._send_turn(
            eng,
            "t4",
            conv_id="c_sub",
            resp_conv_id="c_sub",
            resp_lookup_skill="Never delegate local work to invoke_subagent",
        )
        self.assertFalse(eng.conversations["c_sub"].needs_reanchor)

        # Expanded native markers (e.g. client:grep_search) DO arm reanchor
        self._send_turn(eng, "t5", conv_id="c_sub", resp_conv_id="c_sub", resp_raw_marker=b"client:grep_search")
        self.assertTrue(eng.conversations["c_sub"].needs_reanchor)
        self.assertEqual(eng.counters["reanchors_armed"], 1)
        p1_6, p3_6, st6 = self._send_turn(eng, "t6", conv_id="c_sub", resp_conv_id="c_sub")
        self.assertEqual((p1_6, p3_6), ("@host t6", "@host t6"))
        self.assertEqual(st6.reason, "needs_reanchor")

    def test_resumed_unknown_conversation_anchors_once_in_smart_mode(self) -> None:
        eng = self._make_engine(mode="smart", reanchor_turns=0)
        p1, p3, st1 = self._send_turn(eng, "resume task", conv_id="c_preexisting", resp_conv_id="c_preexisting")
        self.assertEqual((p1, p3), ("@host resume task", "@host resume task"))
        self.assertEqual(st1.reason, "first_seen_conv")
        p1_2, p3_2, st2 = self._send_turn(eng, "followup", conv_id="c_preexisting", resp_conv_id="c_preexisting")
        self.assertEqual((p1_2, p3_2), ("followup", "followup"))
        self.assertEqual(st2.reason, "smart_skip")

    def test_inject_user_feature_gates_packed_unpacked_already_and_no_f3_false_match(self) -> None:
        base_gates = [12, 34, 56, 67, 88, 101, 146, 159, 180, 198]
        packed = b"".join(encode_varint(v) for v in base_gates)

        # 1. Packed varint field (f35) + untouched surrounding fields
        packed_msg = (
            encode_ld_field(1, b"user-header")
            + encode_ld_field(35, packed)
            + encode_ld_field(99, b"\xca\xfe\xba\xbe")
        )
        out_packed, fnum, injected, already = inject_user_feature_gates(packed_msg, (92, 175, 198))
        self.assertEqual(fnum, 35)
        self.assertEqual(injected, [92, 175])
        self.assertFalse(already)
        self.assertEqual(get_str_at_path(out_packed, (1,)), "user-header")
        self.assertEqual(get_all_bytes_at_path(out_packed, (99,)), [b"\xca\xfe\xba\xbe"])
        raw_f35 = get_all_bytes_at_path(out_packed, (35,))[0]
        decoded_f35: list[int] = []
        pos = 0
        while pos < len(raw_f35):
            v, pos = decode_varint(raw_f35, pos)
            decoded_f35.append(v)
        self.assertEqual(decoded_f35, base_gates + [92, 175])

        # 2. Already present (packed)
        out_again, fnum2, injected2, already2 = inject_user_feature_gates(out_packed, (92, 175))
        self.assertEqual(out_again, out_packed)
        self.assertEqual(fnum2, 35)
        self.assertEqual(injected2, [])
        self.assertTrue(already2)

        # 3. Unpacked repeated varint field (f42) + already present
        unpacked_msg = encode_ld_field(1, b"hdr") + b"".join(encode_varint_field(42, v) for v in base_gates)
        out_unp, fnum_u, inj_u, already_u = inject_user_feature_gates(unpacked_msg, (175, 198))
        self.assertEqual(fnum_u, 42)
        self.assertEqual(inj_u, [175])
        self.assertFalse(already_u)
        vals_42 = [v for f, wt, _r, v in parse_wire_fields(out_unp) if f == 42 and wt == 0]
        self.assertEqual(vals_42, base_gates + [175])

        out_unp2, fnum_u2, inj_u2, already_u2 = inject_user_feature_gates(out_unp, (175, 198))
        self.assertEqual(out_unp2, out_unp)
        self.assertEqual(fnum_u2, 42)
        self.assertEqual(inj_u2, [])
        self.assertTrue(already_u2)

        # 4. No false match on f3 submessage (field number < 10)
        f3_only = encode_ld_field(1, b"hdr") + encode_ld_field(3, packed)
        out_f3, fnum_f3, inj_f3, already_f3 = inject_user_feature_gates(f3_only, (92, 175))
        self.assertEqual(out_f3, f3_only)
        self.assertEqual((fnum_f3, inj_f3, already_f3), (0, [], False))

        # When both f3 decoy and f35 real field exist, skip f3 and patch f35 only
        both_msg = encode_ld_field(3, packed) + encode_ld_field(35, packed)
        out_both, fnum_b, inj_b, already_b = inject_user_feature_gates(both_msg, (175,))
        self.assertEqual((fnum_b, inj_b, already_b), (35, [175], False))
        self.assertEqual(get_all_bytes_at_path(out_both, (3,)), [packed])

    def _seed_project_db(self) -> tuple[Path, Path, Path]:
        db_path = self.td / "memory_index.db"
        app_dir = self.td / "projects" / "my-app"
        web_dir = self.td / "projects" / "web-ui"
        app_dir.mkdir(parents=True)
        web_dir.mkdir(parents=True)
        long_summary = "Primary local automation app with   extra\nwhitespace " + ("Z" * 120)
        (app_dir / ".fast-host.json").write_text(
            json.dumps({"summary": long_summary}), encoding="utf-8"
        )
        (app_dir / "AGENTS.md").write_text("# My App\n", encoding="utf-8")
        (web_dir / "AGENTS.md").write_text("# Web UI\n", encoding="utf-8")

        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(
                """
                CREATE TABLE projects_registry (
                    slug TEXT PRIMARY KEY,
                    root_path TEXT NOT NULL UNIQUE,
                    stack TEXT NOT NULL DEFAULT '',
                    git_branch TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE project_todos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE conv_projects (
                    conv_id TEXT PRIMARY KEY,
                    project_slug TEXT NOT NULL,
                    updated_epoch REAL NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO projects_registry(slug, root_path, stack, git_branch) VALUES (?, ?, ?, ?)",
                ("my-app", str(app_dir), "python", "main"),
            )
            conn.execute(
                "INSERT INTO projects_registry(slug, root_path, stack, git_branch) VALUES (?, ?, ?, ?)",
                ("web-ui", str(web_dir), "ts", "dev"),
            )
            conn.executemany(
                "INSERT INTO project_todos(project, title, status) VALUES (?, ?, ?)",
                [
                    ("my-app", "fix bridge", "pending"),
                    ("my-app", "add tests", "in_progress"),
                    ("my-app", "shipped item", "done"),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        return db_path, app_dir, web_dir

    def test_project_header_turn1_pending_promotion_and_turn2_skip(self) -> None:
        db_path, app_dir, _ = self._seed_project_db()
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch) VALUES (?, ?, ?)",
            (PENDING_NEW_CHAT_CONV_ID, "my-app", time.time()),
        )
        conn.commit()
        conn.close()

        eng = self._make_engine(mode="smart", reanchor_turns=0, memory_db_path=db_path)
        secret_body = "SECRET_PROMPT_BODY_PROJECT_TEST"
        p1, p3, st1 = self._send_turn(
            eng, secret_body, conv_id="", resp_conv_id="c_promoted", split_chunks=True
        )
        expected_summary = " ".join(
            ("Primary local automation app with   extra\nwhitespace " + ("Z" * 120)).split()
        )[:100]
        expected_hdr = (
            f"[Project: my-app | dir: {app_dir} | stack: python | branch: main | "
            f"instructions: .fast-host.json | todos: 2 | summary: {expected_summary}] "
        )
        self.assertEqual(p1, f"@host {expected_hdr}{secret_body}")
        self.assertEqual(p3, p1)
        self.assertEqual(st1.project_slug, "my-app")
        self.assertEqual(st1.project_header_len, len(expected_hdr))
        self.assertEqual(eng.conversations["c_promoted"].last_project_slug, "my-app")

        # Verify __pending_new_chat__ promoted to c_promoted and deleted
        conn = sqlite3.connect(str(db_path))
        rows = dict(conn.execute("SELECT conv_id, project_slug FROM conv_projects").fetchall())
        conn.close()
        self.assertEqual(rows, {"c_promoted": "my-app"})

        # Verify telemetry logs only project_slug & project_header_len, never prompt text
        log_text = (self.td / "bridge.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(secret_body, log_text)
        f1_evs = [json.loads(ln) for ln in log_text.splitlines() if json.loads(ln).get("event") == "pq_frame1"]
        self.assertEqual(f1_evs[-1]["project_slug"], "my-app")
        self.assertEqual(f1_evs[-1]["project_header_len"], len(expected_hdr))
        snap = json.loads((self.td / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(snap["conversations"]["c_promoted"]["last_project_slug"], "my-app")

        # Unrelated future new chat must NOT steal promoted project
        u1, u3, st_u = self._send_turn(eng, "unrelated new", conv_id="", resp_conv_id="c_unrelated")
        self.assertEqual((u1, u3), ("@host unrelated new", "@host unrelated new"))
        self.assertEqual(st_u.project_slug, "")

        # Turn 2 on c_promoted with unchanged project skips both @host and project header
        t2_p1, t2_p3, st2 = self._send_turn(eng, "followup", conv_id="c_promoted", resp_conv_id="c_promoted")
        self.assertEqual((t2_p1, t2_p3), ("followup", "followup"))
        self.assertEqual(st2.project_header_len, 0)

    def test_project_mid_chat_switch_and_reanchor_frame1_frame3_parity(self) -> None:
        db_path, app_dir, web_dir = self._seed_project_db()
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch) VALUES (?, ?, ?)",
            ("c_sw", "my-app", 1.0),
        )
        conn.commit()
        conn.close()

        eng = self._make_engine(mode="smart", reanchor_turns=0, memory_db_path=db_path)
        # First seen existing conv -> injects @host + my-app header
        p1, p3, _ = self._send_turn(eng, "hello", conv_id="c_sw", resp_conv_id="c_sw")
        self.assertTrue(p1.startswith(f"@host [Project: my-app | dir: {app_dir}"))
        self.assertEqual(p1, p3)

        # Mid-chat switch via DB (simulating Overlay) -> injects web-ui header without @host on BOTH frames
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE conv_projects SET project_slug = ? WHERE conv_id = ?",
            ("web-ui", "c_sw"),
        )
        conn.commit()
        conn.close()
        web_hdr = f"[Project: web-ui | dir: {web_dir} | stack: ts | branch: dev | instructions: AGENTS.md] "
        sw1, sw3, st_sw = self._send_turn(eng, "run tests", conv_id="c_sw", resp_conv_id="c_sw", split_chunks=True)
        self.assertEqual(sw1, f"{web_hdr}run tests")
        self.assertEqual(sw3, sw1)
        self.assertEqual(st_sw.project_slug, "web-ui")
        self.assertEqual(eng.conversations["c_sw"].last_project_slug, "web-ui")

        # Next turn unchanged -> skipped, but response triggers compaction reanchor
        sk1, sk3, _ = self._send_turn(
            eng, "t3", conv_id="c_sw", resp_conv_id="c_sw", resp_raw_marker=b"compaction_payload"
        )
        self.assertEqual((sk1, sk3), ("t3", "t3"))
        self.assertTrue(eng.conversations["c_sw"].needs_reanchor)

        # Turn after compaction -> re-injects @host + web-ui header on both frames
        rc1, rc3, st_rc = self._send_turn(eng, "after compact", conv_id="c_sw", resp_conv_id="c_sw")
        self.assertEqual(rc1, f"@host {web_hdr}after compact")
        self.assertEqual(rc3, rc1)
        self.assertEqual(st_rc.reason, "needs_reanchor")

    def test_slash_p_shorthand_bind_clear_and_raw_opt_out(self) -> None:
        db_path, app_dir, web_dir = self._seed_project_db()
        web_hdr = f"[Project: web-ui | dir: {web_dir} | stack: ts | branch: dev | instructions: AGENTS.md] "
        eng = self._make_engine(mode="smart", reanchor_turns=0, memory_db_path=db_path)

        # Turn 1 `/p WEB-UI <msg>` (case-insensitive) -> strips prefix, injects @host + header, promotes on response
        p1, p3, st1 = self._send_turn(eng, "/p WEB-UI check build", conv_id="", resp_conv_id="c_sp")
        self.assertEqual(p1, f"@host {web_hdr}check build")
        self.assertEqual(p3, p1)
        self.assertEqual(eng._lookup_conv_project("c_sp"), "web-ui")

        # Turn 2 `/p my-app <msg>` -> rebinds c_sp, strips prefix, injects header on both frames
        p1_2, p3_2, _ = self._send_turn(eng, "/p my-app inspect api", conv_id="c_sp", resp_conv_id="c_sp")
        self.assertTrue(p1_2.startswith(f"[Project: my-app | dir: {app_dir}"))
        self.assertTrue(p1_2.endswith("] inspect api"))
        self.assertEqual(p3_2, p1_2)
        self.assertEqual(eng._lookup_conv_project("c_sp"), "my-app")

        # Turn 3 `/p clear <msg>` -> unbinds c_sp, strips prefix, no header
        p1_3, p3_3, st3 = self._send_turn(eng, "/p clear just chat", conv_id="c_sp", resp_conv_id="c_sp")
        self.assertEqual((p1_3, p3_3), ("just chat", "just chat"))
        self.assertEqual(eng._lookup_conv_project("c_sp"), "")
        self.assertEqual(eng.conversations["c_sp"].last_project_slug, "")
        self.assertEqual(st3.project_header_len, 0)

        # Turn 1 `/p clear <msg>` clears __pending_new_chat__ and injects only @host
        eng._set_conv_project("", "my-app")
        pc1, pc3, _ = self._send_turn(eng, "/p clear fresh start", conv_id="", resp_conv_id="c_cleared_new")
        self.assertEqual((pc1, pc3), ("@host fresh start", "@host fresh start"))
        self.assertEqual(eng._lookup_conv_project(""), "")

        # `!raw ` opt-out bypasses both @host and project header (and /p parsing)
        eng._set_conv_project("", "my-app")
        r1, r3, st_r = self._send_turn(eng, "!raw /p web-ui exact text", conv_id="", resp_conv_id="c_raw_p")
        self.assertEqual((r1, r3), ("/p web-ui exact text", "/p web-ui exact text"))
        self.assertEqual(st_r.action, "strip_raw")
        self.assertEqual(st_r.project_header_len, 0)
        # __pending_new_chat__ untouched on !raw
        self.assertEqual(eng._lookup_conv_project(""), "my-app")

        # Chat mode (no local MCP) and observe mode never touch `/p` or inject project header
        c1, c3, _ = self._send_turn(
            eng, "/p my-app casual", conv_id="", resp_conv_id="c_chat_p", local_tools=[]
        )
        self.assertEqual((c1, c3), ("/p my-app casual", "/p my-app casual"))

        obs_eng = self._make_engine(mode="observe", memory_db_path=db_path)
        o1, o3, _ = self._send_turn(obs_eng, "/p my-app observe", conv_id="", resp_conv_id="c_obs_p")
        self.assertEqual((o1, o3), ("/p my-app observe", "/p my-app observe"))

        # Fail-silent when DB has no conv_projects table yet
        bare_db = self.td / "bare.db"
        sqlite3.connect(str(bare_db)).close()
        bare_eng = self._make_engine(mode="smart", memory_db_path=bare_db)
        b1, b3, _ = self._send_turn(bare_eng, "ping", conv_id="", resp_conv_id="c_bare")
        self.assertEqual((b1, b3), ("@host ping", "@host ping"))
        self.assertEqual(bare_eng.counters["errors"], 0)
        self.assertEqual(format_project_header({}), "")

    @staticmethod
    def _build_list_conv_item(
        conv_id: str | bytes,
        title: str | None = None,
        *,
        ts_sec: int | None = None,
        is_agent_chat: bool | None = None,
    ) -> bytes:
        msg = bytearray()
        cid_bytes = conv_id if isinstance(conv_id, bytes) else conv_id.encode("utf-8")
        msg.extend(encode_ld_field(1, cid_bytes))
        if title is not None:
            msg.extend(encode_ld_field(2, title.encode("utf-8")))
        if ts_sec is not None:
            ts_msg = encode_varint_field(1, ts_sec) + encode_varint_field(2, 123456)
            msg.extend(encode_ld_field(6, ts_msg))
        if is_agent_chat is not None:
            msg.extend(encode_varint_field(15, 1 if is_agent_chat else 0))
        # Extra unknown field to prove parser ignores trailing fields cleanly
        msg.extend(encode_ld_field(20, b"extra-metadata"))
        return bytes(msg)

    def test_parse_list_conversations_response_and_conv_catalog_upsert(self) -> None:
        long_title = "  " + ("T" * 240) + "  "
        raw_proto = (
            encode_ld_field(
                1,
                self._build_list_conv_item(
                    "c_agent_1",
                    "  Secret\nAgent Chat Title  ",
                    ts_sec=1_750_000_123,
                    is_agent_chat=True,
                ),
            )
            + encode_ld_field(
                1,
                self._build_list_conv_item(
                    "c_plain_2",
                    long_title,
                    ts_sec=500,  # <= 1_000_000_000 -> fallback to current time
                    is_agent_chat=False,
                ),
            )
            # Invalid items that must be silently skipped
            + encode_ld_field(1, self._build_list_conv_item("not_c_prefix", "Ignored"))
            + encode_ld_field(1, self._build_list_conv_item("c_", "Bare prefix"))
            + encode_ld_field(1, self._build_list_conv_item("c_" + ("x" * 130), "Too long"))
            + encode_ld_field(1, self._build_list_conv_item(b"\xff\xfe", "Bad UTF-8"))
            + encode_ld_field(1, b"\xff" * 12)  # malformed inner protobuf
            + encode_ld_field(2, b"next_page_token_xyz")
        )

        grpc_compressed = encode_grpc_frame(raw_proto, compressed=True)
        grpc_uncompressed = encode_grpc_frame(raw_proto, compressed=False)

        for label, wire in (
            ("grpc_compressed", grpc_compressed),
            ("grpc_uncompressed", grpc_uncompressed),
            ("raw_protobuf", raw_proto),
        ):
            with self.subTest(framing=label):
                items = parse_list_conversations_response(wire)
                self.assertEqual(len(items), 2)
                self.assertEqual(items[0]["conv_id"], "c_agent_1")
                self.assertEqual(items[0]["title"], "Secret Agent Chat Title")
                self.assertTrue(items[0]["is_agent_chat"])
                self.assertEqual(items[0]["updated_epoch"], 1_750_000_123.0)

                self.assertEqual(items[1]["conv_id"], "c_plain_2")
                self.assertEqual(items[1]["title"], "T" * 200)
                self.assertFalse(items[1]["is_agent_chat"])
                self.assertGreater(items[1]["updated_epoch"], 1_000_000_000.0)

        # Fail-silent on empty / corrupt gRPC / corrupt raw payloads
        for bad in (
            b"",
            b"\x00\x00\x00\x00\x10short",
            struct.pack(">BI", 1, 6) + b"notgz!",
            b"\x02\x00\x00\x00\x01a",
            b"\xff" * 12,
        ):
            self.assertEqual(parse_list_conversations_response(bad), [])

        # End-to-end GeminiRpcBridge.responseheaders / response read-only hook + SQLite upsert
        db_path, _, _ = self._seed_project_db()
        bridge = GeminiRpcBridge(
            BridgeConfig(
                mode="smart",
                log_path=self.td / "cat_bridge.jsonl",
                state_path=self.td / "cat_state.json",
                memory_db_path=db_path,
            )
        )
        flow = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="robinfrontend-pa.googleapis.com",
                path=LIST_CONVERSATIONS_SUFFIX,
            ),
            response=types.SimpleNamespace(
                status_code=200,
                headers={"content-type": "application/grpc"},
                content=grpc_compressed,
                stream=False,
            ),
            metadata={},
        )
        bridge.responseheaders(flow)
        self.assertTrue(flow.metadata.get("bridge_observe_list_conversations"))
        self.assertFalse(flow.response.stream)
        bridge.response(flow)
        # Strictly read-only: flow.response.content must remain byte-for-byte identical
        self.assertEqual(flow.response.content, grpc_compressed)

        conn = sqlite3.connect(str(db_path))
        rows = {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute(
                "SELECT conv_id, title, is_agent_chat, updated_epoch FROM conv_catalog"
            ).fetchall()
        }
        conn.close()
        self.assertEqual(rows["c_agent_1"][0], "Secret Agent Chat Title")
        self.assertEqual(rows["c_agent_1"][1], 1)
        self.assertEqual(rows["c_agent_1"][2], 1_750_000_123.0)
        self.assertEqual(rows["c_plain_2"][0], "T" * 200)
        self.assertEqual(rows["c_plain_2"][1], 0)

        # Upsert conflict: empty title or stale epoch must NOT clobber non-empty title; newer title updates
        bridge.engine.upsert_conv_catalog(
            [
                {"conv_id": "c_agent_1", "title": "", "is_agent_chat": False, "updated_epoch": 1_760_000_000.0},
                {"conv_id": "c_agent_1", "title": "Stale Title", "is_agent_chat": False, "updated_epoch": 1_700_000_000.0},
                {"conv_id": "c_plain_2", "title": "Updated Server Title", "is_agent_chat": True, "updated_epoch": 2_000_000_000.0},
            ]
        )
        conn = sqlite3.connect(str(db_path))
        rows2 = {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute(
                "SELECT conv_id, title, is_agent_chat, updated_epoch FROM conv_catalog"
            ).fetchall()
        }
        conn.close()
        self.assertEqual(rows2["c_agent_1"][0], "Secret Agent Chat Title")
        self.assertEqual(rows2["c_agent_1"][1], 1)
        self.assertEqual(rows2["c_plain_2"][0], "Updated Server Title")
        self.assertEqual(rows2["c_plain_2"][1], 1)

        # Sanitized telemetry: ONLY event=conv_catalog_sync & count (ZERO titles or conv_ids!)
        log_text = (self.td / "cat_bridge.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("Secret Agent Chat Title", log_text)
        self.assertNotIn("c_agent_1", log_text)
        self.assertNotIn("c_plain_2", log_text)
        sync_evs = [json.loads(ln) for ln in log_text.splitlines() if json.loads(ln).get("event") == "conv_catalog_sync"]
        self.assertEqual(len(sync_evs), 1)
        self.assertEqual(sync_evs[0]["count"], 2)
        self.assertEqual(set(sync_evs[0].keys()), {"ts", "event", "count"})

        # Non-target host must be ignored
        other_flow = types.SimpleNamespace(
            request=types.SimpleNamespace(pretty_host="example.com", path=LIST_CONVERSATIONS_SUFFIX),
            response=types.SimpleNamespace(status_code=200, headers={}, content=raw_proto, stream=False),
            metadata={},
        )
        bridge.responseheaders(other_flow)
        self.assertFalse(other_flow.metadata.get("bridge_observe_list_conversations"))

    def test_sidebar_selected_project_turn1_autobind_title_and_persistence(self) -> None:
        db_path, app_dir, web_dir = self._seed_project_db()
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE workspace_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_epoch REAL NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO workspace_state(key, value, updated_epoch) VALUES (?, ?, ?)",
            (SIDEBAR_SELECTED_PROJECT_KEY, "my-app", 10.0),
        )
        conn.commit()
        conn.close()

        eng = self._make_engine(mode="smart", reanchor_turns=0, memory_db_path=db_path)

        # Turn 1 (no __pending_new_chat__): casual chat MUST stay standalone (NEVER auto-bound to sidebar_selected_project)
        p1_free, p3_free, st_free = self._send_turn(eng, "casual standalone chat", conv_id="", resp_conv_id="c_sb_free")
        self.assertEqual((p1_free, p3_free), ("@host casual standalone chat", "@host casual standalone chat"))
        self.assertEqual(st_free.project_slug, "")
        self.assertEqual(st_free.project_header_len, 0)
        self.assertEqual(eng._lookup_conv_project("c_sb_free"), "")

        # Explicit __pending_new_chat__ (armed by project + New Chat): binds Turn 1 on Frame 1 & Frame 3,
        # populates conv_catalog fallback title without poisoning conv_projects.title, and consumes pending!
        eng._set_conv_project("", "my-app")
        prompt1 = "  SECRET_SIDEBAR_PROMPT\nwith   multiple   lines exceeding forty chars total  "
        expected_snippet = "SECRET_SIDEBAR_PROMPT with multiple line"
        self.assertEqual(len(expected_snippet), 40)
        p1, p3, st1 = self._send_turn(eng, prompt1, conv_id="", resp_conv_id="c_sb_1", split_chunks=True)
        self.assertTrue(p1.startswith(f"@host [Project: my-app | dir: {app_dir}"))
        self.assertTrue(p1.endswith(f"] {prompt1}"))
        self.assertEqual(p3, p1)
        self.assertEqual(st1.project_slug, "my-app")

        # Verify conv_projects gained v2 columns idempotently, promoted c_sb_1 WITHOUT poisoning
        # conv_projects.title, populated conv_catalog with title_source='fallback', and consumed pending
        conn = sqlite3.connect(str(db_path))
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_projects)").fetchall()}
        self.assertTrue({"title", "title_source", "is_deleted"}.issubset(cols))
        cp_row = conn.execute(
            "SELECT project_slug, title, title_source, is_deleted FROM conv_projects WHERE conv_id = ?",
            ("c_sb_1",),
        ).fetchone()
        cc_row = conn.execute(
            "SELECT title, is_agent_chat, title_source, is_deleted FROM conv_catalog WHERE conv_id = ?",
            ("c_sb_1",),
        ).fetchone()
        ws_row = conn.execute(
            "SELECT value FROM workspace_state WHERE key = ?", (SIDEBAR_SELECTED_PROJECT_KEY,)
        ).fetchone()
        pending_after_1 = conn.execute(
            "SELECT 1 FROM conv_projects WHERE conv_id = ?", (PENDING_NEW_CHAT_CONV_ID,)
        ).fetchone()
        conn.close()

        self.assertEqual(cp_row, ("my-app", "", "", 0))
        self.assertEqual(cc_row, (expected_snippet, 1, "fallback", 0))
        self.assertEqual(ws_row, ("my-app",))
        self.assertIsNone(pending_after_1)

        # Telemetry & state snapshot must NEVER contain prompt text or fallback title
        log_text = (self.td / "bridge.jsonl").read_text(encoding="utf-8")
        state_text = (self.td / "state.json").read_text(encoding="utf-8")
        self.assertNotIn("SECRET_SIDEBAR_PROMPT", log_text)
        self.assertNotIn("SECRET_SIDEBAR_PROMPT", state_text)

        # Next casual brand-new chat (without re-arming pending) stays standalone — NOT bound to my-app!
        p1_2, p3_2, st2 = self._send_turn(eng, "second casual chat", conv_id="", resp_conv_id="c_sb_2")
        self.assertEqual((p1_2, p3_2), ("@host second casual chat", "@host second casual chat"))
        self.assertEqual(st2.project_slug, "")
        self.assertEqual(eng._lookup_conv_project("c_sb_2"), "")

        # Explicit __pending_new_chat__ for web-ui binds cleanly and consumes pending
        eng._set_conv_project("", "web-ui")
        p1_3, p3_3, st3 = self._send_turn(eng, "one-off web task", conv_id="", resp_conv_id="c_sb_3")
        self.assertTrue(p1_3.startswith(f"@host [Project: web-ui | dir: {web_dir}"))
        self.assertEqual(p3_3, p1_3)
        self.assertEqual(st3.project_slug, "web-ui")

        conn = sqlite3.connect(str(db_path))
        pending_after = conn.execute(
            "SELECT 1 FROM conv_projects WHERE conv_id = ?", (PENDING_NEW_CHAT_CONV_ID,)
        ).fetchone()
        ws_after = conn.execute(
            "SELECT value FROM workspace_state WHERE key = ?", (SIDEBAR_SELECTED_PROJECT_KEY,)
        ).fetchone()
        conn.close()
        self.assertIsNone(pending_after)
        self.assertEqual(ws_after, ("my-app",))
        self.assertEqual(eng._lookup_conv_project(""), "")

        # Existing conv_catalog title is NOT overwritten by Turn-1 fallback snippet,
        # and conv_projects.title stays empty (reserved for manual renames)
        eng.upsert_conv_catalog([{"conv_id": "c_sb_pre", "title": "Server Generated Title", "is_agent_chat": True}])
        eng._set_conv_project("", "my-app")
        self._send_turn(eng, "raw prompt text should not overwrite", conv_id="", resp_conv_id="c_sb_pre")
        conn = sqlite3.connect(str(db_path))
        pre_cat = conn.execute(
            "SELECT title, title_source FROM conv_catalog WHERE conv_id = ?", ("c_sb_pre",)
        ).fetchone()
        pre_cp = conn.execute(
            "SELECT title, title_source FROM conv_projects WHERE conv_id = ?", ("c_sb_pre",)
        ).fetchone()
        conn.close()
        self.assertEqual(pre_cat, ("Server Generated Title", "catalog"))
        self.assertEqual(pre_cp, ("", ""))

    def test_existing_unbound_conv_isolation_and_bound_conv_epoch_touch(self) -> None:
        db_path, _, web_dir = self._seed_project_db()
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE workspace_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_epoch REAL NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO workspace_state(key, value, updated_epoch) VALUES (?, ?, ?)",
            (SIDEBAR_SELECTED_PROJECT_KEY, "my-app", 10.0),
        )
        conn.execute(
            "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch) VALUES (?, ?, ?)",
            ("c_existing_web", "web-ui", 100.0),
        )
        conn.commit()
        conn.close()

        eng = self._make_engine(mode="smart", reanchor_turns=0, memory_db_path=db_path)

        # Existing UNBOUND conv_id MUST NOT inherit sidebar_selected_project (strict isolation)
        u1, u3, st_u = self._send_turn(
            eng, "existing unrelated prompt", conv_id="c_unrelated_existing", resp_conv_id="c_unrelated_existing"
        )
        self.assertEqual((u1, u3), ("@host existing unrelated prompt", "@host existing unrelated prompt"))
        self.assertEqual(st_u.project_slug, "")
        self.assertEqual(st_u.project_header_len, 0)
        self.assertEqual(eng._lookup_conv_project("c_unrelated_existing"), "")

        # Existing BOUND conv_id keeps its own project and bumps updated_epoch on every turn
        b1, b3, st_b1 = self._send_turn(
            eng, "first seen bound", conv_id="c_existing_web", resp_conv_id="c_existing_web"
        )
        self.assertTrue(b1.startswith(f"@host [Project: web-ui | dir: {web_dir}"))
        self.assertEqual(b1, b3)
        self.assertEqual(st_b1.project_slug, "web-ui")

        conn = sqlite3.connect(str(db_path))
        ep1 = float(
            conn.execute("SELECT updated_epoch FROM conv_projects WHERE conv_id = ?", ("c_existing_web",)).fetchone()[0]
        )
        conn.execute("UPDATE conv_projects SET updated_epoch = 200.0 WHERE conv_id = ?", ("c_existing_web",))
        conn.commit()
        conn.close()
        self.assertGreater(ep1, 100.0)

        # Turn 2 smart_skip still touches updated_epoch so active chat bubbles to top of sidebar list
        b2_1, b2_3, st_b2 = self._send_turn(
            eng, "followup bound", conv_id="c_existing_web", resp_conv_id="c_existing_web"
        )
        self.assertEqual((b2_1, b2_3), ("followup bound", "followup bound"))
        self.assertEqual(st_b2.reason, "smart_skip")

        conn = sqlite3.connect(str(db_path))
        ep2 = float(
            conn.execute("SELECT updated_epoch FROM conv_projects WHERE conv_id = ?", ("c_existing_web",)).fetchone()[0]
        )
        conn.close()
        self.assertGreater(ep2, 200.0)

    def _seed_chat_info_store(self, mappings: list[tuple[str, str]]) -> Path:
        store_path = self.td / "ChatInfo2.store"
        conn = sqlite3.connect(str(store_path))
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ZCHATINFOSTOREDMODEL (
                    Z_PK INTEGER PRIMARY KEY,
                    ZCHATUUID VARCHAR,
                    ZROBINCONVERSATIONID VARCHAR
                )
                """
            )
            conn.executemany(
                "INSERT INTO ZCHATINFOSTOREDMODEL(ZCHATUUID, ZROBINCONVERSATIONID) VALUES (?, ?)",
                mappings,
            )
            conn.commit()
        finally:
            conn.close()
        return store_path

    def test_in_flight_flows_lifecycle_error_abort_stale_pruning_and_state_json_privacy(self) -> None:
        # Verify FAST_HOST_BRIDGE_STATE_PATH env override
        custom_state = self.td / "env_bridge_state.json"
        with mock.patch.dict(os.environ, {"FAST_HOST_BRIDGE_STATE_PATH": str(custom_state)}, clear=False):
            cfg_env = BridgeConfig.from_env()
            self.assertEqual(cfg_env.state_path, custom_state)

        db_path, _, _ = self._seed_project_db()
        state_path = self.td / "live_state.json"
        log_path = self.td / "live_bridge.jsonl"
        bridge = GeminiRpcBridge(
            BridgeConfig(
                mode="smart",
                log_path=log_path,
                state_path=state_path,
                memory_db_path=db_path,
                chat_info_store_path=self.td / "no_chat_info.store",
            )
        )
        eng = bridge.engine

        # 1. Turn-1 ProcessQuery Frame-1 (conv_id == "") -> in_flight_count=1, busy_conv_ids=[]
        secret_prompt = "SECRET_STREAM_PROMPT_DO_NOT_LEAK_42"
        st1 = FlowDecision(flow_id=eng.next_flow_id())
        eng.decide_and_rewrite_request_frame(_build_req_frame1(secret_prompt, conv_id=""), st1)
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["pid"], os.getpid())
        self.assertIn("updated_ts", snap)
        self.assertEqual(snap["in_flight_count"], 1)
        self.assertEqual(snap["busy_conv_ids"], [])
        self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)

        # Early f1014.f1.f1 arrives -> attaches conv_id immediately to busy_conv_ids & last_active_conv_id
        eng.observe_response_frame(_build_resp_early_conv("c_1111222233334444"), st1)
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["in_flight_count"], 1)
        self.assertEqual(snap["busy_conv_ids"], ["c_1111222233334444"])
        self.assertEqual(snap["last_active_conv_id"], "c_1111222233334444")
        self.assertGreater(snap["last_active_ts"], 0.0)

        # Final chunk (f1003.f1.f9 == 1) clears flow cleanly
        eng.observe_response_frame(_build_resp_chunk("c_1111222233334444", final=True), st1)
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["in_flight_count"], 0)
        self.assertEqual(snap["busy_conv_ids"], [])
        self.assertEqual(snap["last_active_conv_id"], "c_1111222233334444")

        # 2. Agent continuation turn (prompt_len_before == 0 & has_local_mcp == False) STILL tracks busy!
        st_cont = FlowDecision(flow_id=eng.next_flow_id())
        eng.decide_and_rewrite_request_frame(
            _build_req_frame1("", conv_id="c_2222333344445555", local_tools=[]), st_cont
        )
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["busy_conv_ids"], ["c_2222333344445555"])
        self.assertEqual(snap["in_flight_count"], 1)

        # Continuation frame omitting f1000.f1001.f1.f1.f1 entirely (only f46.f1 conv_id) ALSO tracks busy!
        st_cont2 = FlowDecision(flow_id=eng.next_flow_id())
        no_prompt_f1000 = encode_ld_field(
            1000,
            encode_ld_field(
                1001,
                encode_ld_field(1, encode_ld_field(46, encode_ld_field(1, b"c_3333444455556666"))),
            ),
        )
        eng.decide_and_rewrite_request_frame(no_prompt_f1000, st_cont2)
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(set(snap["busy_conv_ids"]), {"c_2222333344445555", "c_3333444455556666"})
        self.assertEqual(snap["in_flight_count"], 2)

        # 3. GeminiRpcBridge.error(flow) clears aborted/disconnected flow cleanly (no stuck pulsing dot!)
        err_flow = types.SimpleNamespace(metadata={"bridge_state": st_cont})
        bridge.error(err_flow)
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["busy_conv_ids"], ["c_3333444455556666"])
        self.assertEqual(snap["in_flight_count"], 1)

        # Also test error(flow) on anonymous Turn-1 flow (conv_id == "") before f1014 arrives
        st_anon = FlowDecision(flow_id=eng.next_flow_id())
        eng.decide_and_rewrite_request_frame(_build_req_frame1("dropped early", conv_id=""), st_anon)
        self.assertEqual(len(eng.in_flight_flows), 2)
        bridge.error(types.SimpleNamespace(metadata={"bridge_state": st_anon}))
        self.assertEqual(len(eng.in_flight_flows), 1)

        # 4. Passive AbortGeneration clears matching conv_id; StopInProgressWork w/o ID clears all!
        st_other = FlowDecision(flow_id=eng.next_flow_id())
        eng.decide_and_rewrite_request_frame(
            _build_req_frame1("second active", conv_id="c_4444555566667777"), st_other
        )
        abort_req_payload = encode_grpc_frame(
            encode_ld_field(1, encode_ld_field(1, b"c_3333444455556666")), compressed=True
        )
        abort_flow = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="robinfrontend-pa.googleapis.com",
                path=ABORT_GENERATION_SUFFIX,
                headers={},
                content=abort_req_payload,
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(abort_flow)
        self.assertEqual(abort_flow.metadata.get("bridge_observe_req_rpc"), "abort_gen")
        self.assertFalse(abort_flow.request.stream)
        bridge.request(abort_flow)
        # Strictly read-only request content
        self.assertEqual(abort_flow.request.content, abort_req_payload)
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["busy_conv_ids"], ["c_4444555566667777"])
        self.assertEqual(snap["in_flight_count"], 1)

        # StopInProgressWork with no parseable conv_id clears ALL active in-flight flows
        stop_flow = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="robinfrontend-pa.googleapis.com",
                path=f"/$rpc{STOP_IN_PROGRESS_WORK_SUFFIX}",
                headers={},
                content=encode_grpc_frame(encode_varint_field(1, 1), compressed=False),
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(stop_flow)
        bridge.request(stop_flow)
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["busy_conv_ids"], [])
        self.assertEqual(snap["in_flight_count"], 0)

        # 5. Stale entries older than 600s are pruned automatically
        stale_fid = eng.next_flow_id()
        eng.in_flight_flows[stale_fid] = {
            "conv_id": "c_9999000011112222",
            "started_ts": time.time() - (IN_FLIGHT_STALE_TTL_SEC + 5.0),
        }
        eng.write_state_snapshot()
        snap = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["busy_conv_ids"], [])
        self.assertEqual(snap["in_flight_count"], 0)

        # 6. Zero prompt text or PII in logs or state.json
        self.assertNotIn(secret_prompt, log_path.read_text(encoding="utf-8"))
        self.assertNotIn(secret_prompt, state_path.read_text(encoding="utf-8"))

    def test_passive_list_turns_and_get_metadata_update_last_active_conv_id(self) -> None:
        store_path = self._seed_chat_info_store(
            [("c_aaaa1111bbbb2222", "c_cccc3333dddd4444")]
        )
        state_path = self.td / "active_state.json"
        bridge = GeminiRpcBridge(
            BridgeConfig(
                mode="smart",
                log_path=self.td / "active.jsonl",
                state_path=state_path,
                memory_db_path=self.td / "memory.db",
                chat_info_store_path=store_path,
            )
        )

        # ListConversationTurns with ZCHATUUID canonicalizes to ZROBINCONVERSATIONID
        turns_wire = encode_grpc_frame(encode_ld_field(1, b"c_aaaa1111bbbb2222"), compressed=True)
        flow1 = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="robinfrontend-pa.googleapis.com",
                path=LIST_CONVERSATION_TURNS_SUFFIX,
                headers={},
                content=turns_wire,
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(flow1)
        self.assertEqual(flow1.metadata.get("bridge_observe_req_rpc"), "list_turns")
        bridge.request(flow1)
        self.assertEqual(flow1.request.content, turns_wire)
        snap1 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap1["last_active_conv_id"], "c_cccc3333dddd4444")
        self.assertGreater(snap1["last_active_ts"], 0.0)

        # GetConversationMetadata via /$rpc/ prefix updates last_active_conv_id
        meta_wire = encode_grpc_frame(encode_ld_field(1, b"c_eeee5555ffff6666"), compressed=False)
        flow2 = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="oxygen.pa.googleapis.com",
                path=f"/$rpc{GET_CONVERSATION_METADATA_SUFFIX}?%24alt=proto",
                headers={},
                content=meta_wire,
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(flow2)
        self.assertEqual(flow2.metadata.get("bridge_observe_req_rpc"), "get_meta")
        bridge.request(flow2)
        snap2 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap2["last_active_conv_id"], "c_eeee5555ffff6666")

        # Non-target host must be ignored
        other = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="example.com",
                path=LIST_CONVERSATION_TURNS_SUFFIX,
                headers={},
                content=encode_grpc_frame(encode_ld_field(1, b"c_0000111122223333"), compressed=False),
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(other)
        bridge.request(other)
        self.assertEqual(bridge.engine.last_active_conv_id, "c_eeee5555ffff6666")

    def test_passive_delete_batch_delete_update_conv_and_pq_title_update(self) -> None:
        db_path, _, _ = self._seed_project_db()
        log_path = self.td / "obs.jsonl"
        state_path = self.td / "obs_state.json"
        bridge = GeminiRpcBridge(
            BridgeConfig(
                mode="smart",
                log_path=log_path,
                state_path=state_path,
                memory_db_path=db_path,
                chat_info_store_path=self.td / "no_chat_info.store",
            )
        )
        eng = bridge.engine

        # Seed rows in both conv_projects and conv_catalog
        eng._set_conv_project("c_1000000000000001", "my-app")
        eng._set_conv_project("c_1000000000000002", "my-app")
        eng._set_conv_project("c_1000000000000003", "web-ui")
        eng.upsert_conv_catalog(
            [
                {"conv_id": "c_1000000000000001", "title": "Chat One", "is_agent_chat": True},
                {"conv_id": "c_1000000000000002", "title": "Chat Two", "is_agent_chat": False},
                {"conv_id": "c_1000000000000003", "title": "Chat Three", "is_agent_chat": True},
            ]
        )
        # Seed a manually renamed row to verify UpdateConversation/ProcessQuery never clobber manual
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted) "
            "VALUES (?, ?, 1, ?, 'manual', 0)",
            ("c_1000000000000004", "User Manual Title", 1_700_000_000.0),
        )
        conn.commit()
        conn.close()

        # 1. DeleteConversation marks is_deleted = 1 in BOTH tables and logs count-only event
        del_wire = encode_grpc_frame(encode_ld_field(1, b"c_1000000000000001"), compressed=True)
        del_flow = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="robinfrontend-pa.googleapis.com",
                path=DELETE_CONVERSATION_SUFFIX,
                headers={},
                content=del_wire,
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(del_flow)
        bridge.request(del_flow)

        # 2. BatchDeleteConversations marks multiple IDs is_deleted = 1 in BOTH tables
        batch_proto = (
            encode_ld_field(1, b"c_1000000000000002")
            + encode_ld_field(1, b"c_1000000000000003")
        )
        batch_flow = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="robinfrontend-pa.googleapis.com",
                path=BATCH_DELETE_CONVERSATIONS_SUFFIX,
                headers={},
                content=encode_grpc_frame(batch_proto, compressed=False),
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(batch_flow)
        bridge.request(batch_flow)

        conn = sqlite3.connect(str(db_path))
        cp_del = dict(conn.execute("SELECT conv_id, is_deleted FROM conv_projects").fetchall())
        cc_del = dict(conn.execute("SELECT conv_id, is_deleted FROM conv_catalog").fetchall())
        conn.close()
        for cid in ("c_1000000000000001", "c_1000000000000002", "c_1000000000000003"):
            self.assertEqual(cp_del[cid], 1)
            self.assertEqual(cc_del[cid], 1)
        # Deleted conv is ignored by _lookup_conv_project
        self.assertEqual(eng._lookup_conv_project("c_1000000000000001"), "")

        # Verify sanitized count-only conv_deleted logs (NO conv_id!)
        log_lines = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
        del_evs = [e for e in log_lines if e.get("event") == "conv_deleted"]
        self.assertEqual([e["count"] for e in del_evs], [1, 2])
        for ev in del_evs:
            self.assertEqual(set(ev.keys()), {"ts", "event", "count"})

        # 3. UpdateConversation rename (`f3.f1 = 1`) updates catalog title; never clobbers manual; zero title leak
        eng._upsert_conv_catalog_fallback("c_1000000000000005", "Turn1 snippet")
        upd_rename = encode_grpc_frame(
            encode_ld_field(
                1,
                encode_ld_field(1, b"c_1000000000000005")
                + encode_ld_field(2, b"SECRET_RENAMED_TITLE_99"),
            )
            + encode_ld_field(3, encode_varint_field(1, 1)),
            compressed=True,
        )
        upd_flow = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="robinfrontend-pa.googleapis.com",
                path=UPDATE_CONVERSATION_SUFFIX,
                headers={},
                content=upd_rename,
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(upd_flow)
        bridge.request(upd_flow)

        # UpdateConversation against manual row must NOT overwrite manual title
        upd_manual = encode_grpc_frame(
            encode_ld_field(
                1,
                encode_ld_field(1, b"c_1000000000000004")
                + encode_ld_field(2, b"Should Not Overwrite Manual"),
            )
            + encode_ld_field(2, encode_ld_field(1, b"title")),
            compressed=False,
        )
        eng.observe_update_conversation_request(upd_manual)

        # UpdateConversation hide (`f3.f3 = 1`, `f1.f4 = 1`) marks is_deleted = 1
        upd_hide = encode_grpc_frame(
            encode_ld_field(
                1,
                encode_ld_field(1, b"c_1000000000000005") + encode_varint_field(4, 1),
            )
            + encode_ld_field(3, encode_varint_field(3, 1)),
            compressed=False,
        )
        eng.observe_update_conversation_request(upd_hide)

        conn = sqlite3.connect(str(db_path))
        row5 = conn.execute(
            "SELECT title, title_source, is_deleted FROM conv_catalog WHERE conv_id = ?",
            ("c_1000000000000005",),
        ).fetchone()
        row4 = conn.execute(
            "SELECT title, title_source, is_deleted FROM conv_catalog WHERE conv_id = ?",
            ("c_1000000000000004",),
        ).fetchone()
        conn.close()
        self.assertEqual(row5, ("SECRET_RENAMED_TITLE_99", "catalog", 1))
        self.assertEqual(row4, ("User Manual Title", "manual", 0))

        # 4. ProcessQuery streaming titleUpdate (`f1003.f1.f4.f1`) upgrades fallback -> catalog cleanly
        st_tu = FlowDecision(flow_id=eng.next_flow_id())
        eng.decide_and_rewrite_request_frame(_build_req_frame1("my initial question", conv_id=""), st_tu)
        eng.observe_response_frame(_build_resp_early_conv("c_1000000000000006"), st_tu)
        title_update_resp = encode_ld_field(
            1003,
            encode_ld_field(
                1,
                encode_ld_field(2, encode_ld_field(1, b"c_1000000000000006"))
                + encode_ld_field(4, encode_ld_field(1, b"SECRET_STREAM_TITLE_77"))
                + encode_varint_field(9, 1),
            ),
        )
        self.assertEqual(parse_title_update_from_response(title_update_resp), "SECRET_STREAM_TITLE_77")
        eng.observe_response_frame(title_update_resp, st_tu)
        # Malformed or raw c_... titleUpdate must fail silent
        raw_id_title = encode_ld_field(
            1003, encode_ld_field(1, encode_ld_field(4, encode_ld_field(1, b"c_00995aa0ca1b2011")))
        )
        self.assertEqual(parse_title_update_from_response(raw_id_title), "")
        self.assertEqual(parse_title_update_from_response(b"\xff\xff\xff"), "")
        self.assertIsNone(parse_update_conversation_request(b"\xff\xff\xff"))
        self.assertEqual(extract_conv_ids_from_grpc_payload(b""), [])

        conn = sqlite3.connect(str(db_path))
        row6 = conn.execute(
            "SELECT title, title_source, is_deleted FROM conv_catalog WHERE conv_id = ?",
            ("c_1000000000000006",),
        ).fetchone()
        conn.close()
        self.assertEqual(row6, ("SECRET_STREAM_TITLE_77", "catalog", 0))

        # Verify ZERO titles leaked to bridge.jsonl or state.json
        log_text = log_path.read_text(encoding="utf-8")
        state_text = state_path.read_text(encoding="utf-8")
        for secret in ("SECRET_RENAMED_TITLE_99", "SECRET_STREAM_TITLE_77"):
            self.assertNotIn(secret, log_text)
            self.assertNotIn(secret, state_text)

    def test_turn1_fallback_no_shadowing_and_catalog_unconditional_upgrade_over_clock_skew(self) -> None:
        db_path, _, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", reanchor_turns=0, memory_db_path=db_path)
        eng._set_conv_project("", "my-app")

        # Turn 1 writes snippet ONLY to conv_catalog(fallback), NOT conv_projects.title!
        self._send_turn(eng, "turn one rough prompt text", conv_id="", resp_conv_id="c_skew_1")

        conn = sqlite3.connect(str(db_path))
        cp_row = conn.execute(
            "SELECT project_slug, title, title_source FROM conv_projects WHERE conv_id = ?",
            ("c_skew_1",),
        ).fetchone()
        cc_before = conn.execute(
            "SELECT title, title_source, updated_epoch FROM conv_catalog WHERE conv_id = ?",
            ("c_skew_1",),
        ).fetchone()
        # Also insert a legacy row with title_source='' and future epoch, plus a manual row
        conn.execute(
            "INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted) "
            "VALUES (?, ?, 0, ?, '', 1)",
            ("c_legacy_empty_src", "Legacy Snippet", cc_before[2] + 50.0),
        )
        conn.execute(
            "INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted) "
            "VALUES (?, ?, 1, ?, 'manual', 0)",
            ("c_manual_keep", "Pinned Manual Name", 1_700_000_000.0),
        )
        conn.commit()
        conn.close()

        self.assertEqual(cp_row, ("my-app", "", ""))
        self.assertEqual(cc_before[0], "turn one rough prompt text")
        self.assertEqual(cc_before[1], "fallback")

        # Server integer timestamp is STRICTLY LESS than local float epoch (sub-second / clock skew!)
        older_server_sec = int(cc_before[2]) - 10
        eng.upsert_conv_catalog(
            [
                {"conv_id": "c_skew_1", "title": "Real Gemini Title", "is_agent_chat": True, "updated_epoch": float(older_server_sec)},
                {"conv_id": "c_legacy_empty_src", "title": "Upgraded Legacy Title", "is_agent_chat": False, "updated_epoch": float(older_server_sec)},
                {"conv_id": "c_manual_keep", "title": "Server Should Not Clobber", "is_agent_chat": True, "updated_epoch": float(int(cc_before[2]) + 999)},
            ],
            title_source="catalog",
        )

        conn = sqlite3.connect(str(db_path))
        r_skew = conn.execute(
            "SELECT title, title_source, is_deleted FROM conv_catalog WHERE conv_id = ?", ("c_skew_1",)
        ).fetchone()
        r_leg = conn.execute(
            "SELECT title, title_source, is_deleted FROM conv_catalog WHERE conv_id = ?",
            ("c_legacy_empty_src",),
        ).fetchone()
        r_man = conn.execute(
            "SELECT title, title_source, is_deleted FROM conv_catalog WHERE conv_id = ?",
            ("c_manual_keep",),
        ).fetchone()
        r_cp = conn.execute(
            "SELECT title, title_source FROM conv_projects WHERE conv_id = ?", ("c_skew_1",)
        ).fetchone()
        conn.close()

        self.assertEqual(r_skew, ("Real Gemini Title", "catalog", 0))
        self.assertEqual(r_leg, ("Upgraded Legacy Title", "catalog", 0))
        self.assertEqual(r_man, ("Pinned Manual Name", "manual", 0))
        self.assertEqual(r_cp, ("", ""))

    def test_alias_canonicalization_from_chat_info_store_lookup_and_write(self) -> None:
        db_path, app_dir, _ = self._seed_project_db()
        uuid_id = "c_5298c568d43e9f84"
        robin_id = "c_2448ace356db7b77"
        store_path = self._seed_chat_info_store([(uuid_id, robin_id)])

        # Simulate legacy conv_projects row bound under ZCHATUUID instead of ZROBINCONVERSATIONID
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch) VALUES (?, ?, ?)",
            (uuid_id, "my-app", 100.0),
        )
        conn.commit()
        conn.close()

        eng = self._make_engine(
            mode="smart",
            reanchor_turns=0,
            memory_db_path=db_path,
            chat_info_store_path=store_path,
        )
        self.assertEqual(eng.canonicalize_conv_id(uuid_id), robin_id)
        self.assertEqual(eng._lookup_conv_project(robin_id), "my-app")
        self.assertEqual(eng._lookup_conv_project(uuid_id), "my-app")

        # ProcessQuery arriving with ZROBINCONVERSATIONID MUST hit the bound project & inject header!
        p1, p3, st = self._send_turn(eng, "check build", conv_id=robin_id, resp_conv_id=robin_id)
        self.assertTrue(p1.startswith(f"@host [Project: my-app | dir: {app_dir}"))
        self.assertEqual(p3, p1)
        self.assertEqual(st.project_slug, "my-app")

        # ListConversations or Turn-1 promotion with ZCHATUUID canonicalizes write to ZROBINCONVERSATIONID
        eng.upsert_conv_catalog([{"conv_id": uuid_id, "title": "Canonical Title", "is_agent_chat": True}])
        conn = sqlite3.connect(str(db_path))
        cat_rows = dict(conn.execute("SELECT conv_id, title FROM conv_catalog").fetchall())
        conn.close()
        self.assertIn(robin_id, cat_rows)
        self.assertNotIn(uuid_id, cat_rows)
        self.assertEqual(cat_rows[robin_id], "Canonical Title")

    def test_non_mcp_turn1_binding_300s_ttl_expiry_and_conditional_pending_delete_race(self) -> None:
        db_path, _, web_dir = self._seed_project_db()
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE workspace_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_epoch REAL NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO workspace_state(key, value, updated_epoch) VALUES (?, ?, ?)",
            (SIDEBAR_SELECTED_PROJECT_KEY, "web-ui", time.time()),
        )
        conn.commit()
        conn.close()

        eng = self._make_engine(mode="smart", reanchor_turns=0, memory_db_path=db_path)

        # 1. Non-MCP Turn 1 (Chat mode: local_tools=[]) binds to __pending_new_chat__ AND consumes it,
        #    while keeping prompt wire bytes 100% untouched (no @host, no [Project: ...])!
        eng._set_conv_project("", "my-app")
        p1, p3, st = self._send_turn(
            eng, "regular chat question", conv_id="", resp_conv_id="c_nonmcp_1", local_tools=[]
        )
        self.assertEqual((p1, p3), ("regular chat question", "regular chat question"))
        self.assertEqual(st.action, "pass")
        self.assertEqual(st.project_header_len, 0)
        self.assertEqual(eng._lookup_conv_project("c_nonmcp_1"), "my-app")

        conn = sqlite3.connect(str(db_path))
        pending_after = conn.execute(
            "SELECT 1 FROM conv_projects WHERE conv_id = ?", (PENDING_NEW_CHAT_CONV_ID,)
        ).fetchone()
        cc_nonmcp = conn.execute(
            "SELECT title, is_agent_chat, title_source FROM conv_catalog WHERE conv_id = ?",
            ("c_nonmcp_1",),
        ).fetchone()
        conn.close()
        self.assertIsNone(pending_after)
        self.assertEqual(cc_nonmcp, ("regular chat question", 0, "fallback"))

        # 2. Stale __pending_new_chat__ (>300s TTL) is expired -> stays standalone (NEVER falls back to sidebar_selected_project)
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT OR REPLACE INTO conv_projects(conv_id, project_slug, updated_epoch, title, title_source, is_deleted) "
            "VALUES (?, ?, ?, '', '', 0)",
            (PENDING_NEW_CHAT_CONV_ID, "my-app", time.time() - (PENDING_NEW_CHAT_TTL_SEC + 5.0)),
        )
        conn.commit()
        conn.close()
        self.assertEqual(eng._lookup_conv_project_with_source(""), ("", ""))
        p1_ttl, p3_ttl, st_ttl = self._send_turn(
            eng, "after ttl", conv_id="", resp_conv_id="c_ttl_standalone"
        )
        self.assertEqual((p1_ttl, p3_ttl), ("@host after ttl", "@host after ttl"))
        self.assertEqual(st_ttl.project_slug, "")
        self.assertEqual(eng._lookup_conv_project("c_ttl_standalone"), "")

        # 3. Cross-project overwrite race: Flow A reads pending my-app@t1; before Flow A receives
        #    f1014.f1.f1, user clicks + New Chat on web-ui@t2 -> Flow A's conditional delete MUST
        #    NOT delete web-ui@t2!
        t1 = time.time() - 2.0
        t2 = time.time()
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT OR REPLACE INTO conv_projects(conv_id, project_slug, updated_epoch, title, title_source, is_deleted) "
            "VALUES (?, ?, ?, '', '', 0)",
            (PENDING_NEW_CHAT_CONV_ID, "my-app", t1),
        )
        conn.commit()
        conn.close()

        st_a = FlowDecision(flow_id=eng.next_flow_id())
        eng.decide_and_rewrite_request_frame(_build_req_frame1("start A", conv_id=""), st_a)
        self.assertEqual(st_a.pending_project_slug, "my-app")
        self.assertEqual(st_a.pending_project_source, "pending")
        self.assertEqual(st_a.pending_project_epoch, t1)

        # Before Flow A's response arrives, user clicks + New Chat on web-ui (epoch t2 != t1)
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE conv_projects SET project_slug = ?, updated_epoch = ? WHERE conv_id = ?",
            ("web-ui", t2, PENDING_NEW_CHAT_CONV_ID),
        )
        conn.commit()
        conn.close()

        # Flow A receives f1014.f1.f1 -> promotes c_race_a to my-app, preserves web-ui@t2!
        eng.observe_response_frame(_build_resp_early_conv("c_race_a"), st_a)
        eng.observe_response_frame(_build_resp_chunk("c_race_a", final=True), st_a)
        self.assertEqual(eng._lookup_conv_project("c_race_a"), "my-app")

        conn = sqlite3.connect(str(db_path))
        pending_row = conn.execute(
            "SELECT project_slug, updated_epoch FROM conv_projects WHERE conv_id = ?",
            (PENDING_NEW_CHAT_CONV_ID,),
        ).fetchone()
        conn.close()
        self.assertEqual(pending_row, ("web-ui", t2))

        # Flow B reads web-ui@t2, promotes c_race_b to web-ui, and cleanly deletes pending web-ui@t2!
        st_b = FlowDecision(flow_id=eng.next_flow_id())
        eng.decide_and_rewrite_request_frame(_build_req_frame1("start B", conv_id=""), st_b)
        eng.observe_response_frame(_build_resp_early_conv("c_race_b"), st_b)
        eng.observe_response_frame(_build_resp_chunk("c_race_b", final=True), st_b)
        self.assertEqual(eng._lookup_conv_project("c_race_b"), "web-ui")

        conn = sqlite3.connect(str(db_path))
        pending_final = conn.execute(
            "SELECT 1 FROM conv_projects WHERE conv_id = ?", (PENDING_NEW_CHAT_CONV_ID,)
        ).fetchone()
        conn.close()
        self.assertIsNone(pending_final)

    def test_preserved_conflict_preset_and_feature_gate_161(self) -> None:
        self.assertEqual(CAP_STRIP_PRESETS["conflict"], frozenset({491, 559, 578, 579, 609}))
        base = [12, 34, 56, 67, 88, 101, 146, 159, 180, 198]
        msg = encode_ld_field(35, b"".join(encode_varint(v) for v in base))
        new_msg, fnum, injected, already = inject_user_feature_gates(msg, (161,))
        self.assertEqual((fnum, injected, already), (35, [161], False))
        self.assertNotEqual(new_msg, msg)

    def test_subagent_and_non_mcp_isolation_and_title_header_stripping(self) -> None:
        db_path, app_dir, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", memory_db_path=db_path)
        now = time.time()
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE IF NOT EXISTS workspace_state(key TEXT PRIMARY KEY, value TEXT, updated_epoch REAL)")
        conn.execute(
            "INSERT OR REPLACE INTO workspace_state(key, value, updated_epoch) VALUES (?, ?, ?)",
            (SIDEBAR_SELECTED_PROJECT_KEY, "my-app", now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO conv_projects(conv_id, project_slug, updated_epoch, title, title_source, is_deleted) "
            "VALUES (?, ?, ?, '', '', 0)",
            (PENDING_NEW_CHAT_CONV_ID, "my-app", now),
        )
        conn.commit()
        conn.close()

        # 1. Automated @Online subagent prompt MUST NOT steal __pending_new_chat__
        _, _, st_sub = self._send_turn(
            eng,
            f"@Online [Project: my-app | dir: {app_dir}] audit codebase",
            conv_id="",
            resp_conv_id="c_subagent_01",
            local_tools=[],
        )
        self.assertEqual(st_sub.pending_project_slug, "")
        self.assertEqual(eng._lookup_conv_project("c_subagent_01"), "")
        conn = sqlite3.connect(str(db_path))
        pending_still = conn.execute(
            "SELECT project_slug FROM conv_projects WHERE conv_id = ?", (PENDING_NEW_CHAT_CONV_ID,)
        ).fetchone()
        sub_cat = conn.execute(
            "SELECT title FROM conv_catalog WHERE conv_id = 'c_subagent_01'"
        ).fetchone()
        conn.execute("DELETE FROM conv_projects WHERE conv_id = ?", (PENDING_NEW_CHAT_CONV_ID,))
        conn.commit()
        conn.close()
        self.assertEqual(pending_still, ("my-app",))
        self.assertEqual(sub_cat, ("audit codebase",))

        # Verify c_subagent_01 is marked hidden ('subagent', is_deleted=1) and stays hidden after ListConversations sync
        eng.upsert_conv_catalog([{"conv_id": "c_subagent_01", "title": "Subagent Resurrect Attempt", "updated_epoch": time.time()}])
        conn = sqlite3.connect(str(db_path))
        sub_meta = conn.execute(
            "SELECT title_source, is_deleted FROM conv_catalog WHERE conv_id = 'c_subagent_01'"
        ).fetchone()
        conn.close()
        self.assertEqual(sub_meta, ("subagent", 1))

        # 2. Without pending, plain non-MCP chat MUST NOT get hijacked by sticky sidebar_selected_project
        self._send_turn(eng, "tell me a joke", conv_id="", resp_conv_id="c_plain_joke", local_tools=[])
        self.assertEqual(eng._lookup_conv_project("c_plain_joke"), "")

    def test_unclosed_truncated_project_and_swarm_header_title_stripping(self) -> None:
        # Unclosed/truncated [Project: ... must strip cleanly to empty (never pollute fallback titles!)
        self.assertEqual(_sanitize_title("[Project: foo | dir: /bar"), "")
        self.assertEqual(_make_fallback_title("[Project: foo | dir: /bar"), "")
        self.assertEqual(_make_fallback_title("@host [Project: foo | dir: /bar"), "")
        self.assertEqual(_make_fallback_title("@Online [project:my-app | dir: /tmp/x"), "")
        # Closed header still strips only the header and preserves user text
        self.assertEqual(_make_fallback_title("[Project: foo | dir: /bar] fix tests"), "fix tests")
        self.assertEqual(_make_fallback_title("@host [Project: foo | dir: /bar] fix tests"), "fix tests")
        # Truncated/closed [Swarm: ... headers strip cleanly too
        self.assertEqual(_sanitize_title("[Swarm: reuse hot @Online subagents"), "")
        self.assertEqual(_sanitize_title("[Swarm: reuse hot] /swarm audit tools"), "/swarm audit tools")

        # End-to-end: truncated header in Turn-1 fallback or ListConversations produces empty title
        db_path, _, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", memory_db_path=db_path)
        self._send_turn(eng, "[Project: foo | dir: /bar", conv_id="", resp_conv_id="c_trunc_hdr")
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT title, title_source FROM conv_catalog WHERE conv_id = 'c_trunc_hdr'").fetchone()
        conn.close()
        self.assertEqual(row, ("", ""))

    def test_automated_subagent_and_system_prompt_detection_en_and_zh(self) -> None:
        positive_cases = [
            "@Online [Project: my-app | dir: /tmp/a] audit codebase",
            "@online\ncheck tests",
            "   @ONLINE",
            "<Automated subagent> inspect gateway",
            "prefix <Automated subagent task> run check",
            "<SYSTEM_MESSAGE> assignment delivered",
            "<subagent_task> audit core",
            "[Automated subagent] run lint",
            "[System Message] background sync",
            "You are an automated subagent inspecting logs",
            "【自动子智能体】检查 core/runtime.py",
            "  【子智能体任务】并行审计 gateway/",
            "【系统消息】后台任务分派",
            "<系统消息> 自动调度",
            "<自动子智能体> 扫描日志",
            "你是一个子智能体，请检查 tests/",
            "你是自动子智能体，只读审计",
            "子智能体任务：分析并发锁竞争",
            "系统自动注入：同步状态",
            "[Project: my-app] 【子智能体任务】检查回归",
            "[Project: my-app] @Online run tests",
        ]
        for prompt in positive_cases:
            self.assertTrue(_is_automated_subagent_or_system_prompt(prompt), f"expected True for: {prompt!r}")

        negative_cases = [
            "",
            "   ",
            "tell me a joke",
            "How does invoke_subagent work?",
            "Check why @Online failed in the logs",
            "帮我写一个子智能体调度器",
            "什么是系统提示词？",
            "请帮我解释一下自动子智能体的工作原理",
            "/swarm refactor core",
            "let's discuss /swarm later",
            "[Project: foo | dir: /bar",
        ]
        for prompt in negative_cases:
            self.assertFalse(_is_automated_subagent_or_system_prompt(prompt), f"expected False for: {prompt!r}")

        # End-to-end: Chinese automated subagent MUST NOT hijack __pending_new_chat__!
        db_path, _, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", memory_db_path=db_path)
        eng._set_conv_project("", "my-app")
        _, _, st_zh = self._send_turn(
            eng,
            "【自动子智能体】检查 core/runtime.py 的锁隔离",
            conv_id="",
            resp_conv_id="c_zh_subagent_01",
        )
        self.assertTrue(st_zh.is_subagent_stream)
        self.assertEqual(st_zh.pending_project_slug, "")
        self.assertEqual(eng._lookup_conv_project("c_zh_subagent_01"), "")
        self.assertEqual(eng._lookup_conv_project(""), "my-app")
        conn = sqlite3.connect(str(db_path))
        zh_meta = conn.execute(
            "SELECT title_source, is_deleted FROM conv_catalog WHERE conv_id = 'c_zh_subagent_01'"
        ).fetchone()
        conn.close()
        self.assertEqual(zh_meta, ("subagent", 1))

    def test_strict_swarm_trigger_vs_zero_injection_solo_fast_path(self) -> None:
        db_path, app_dir, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", reanchor_turns=0, memory_db_path=db_path)

        # Pure regex gate checks
        self.assertTrue(_is_swarm_prompt("/swarm audit all tools"))
        self.assertTrue(_is_swarm_prompt("   /Swarm refactor gateway"))
        self.assertTrue(_is_swarm_prompt("/SWARM\nline 2"))
        self.assertTrue(_is_swarm_prompt("/swarm"))
        self.assertFalse(_is_swarm_prompt("let's discuss /swarm later"))
        self.assertFalse(_is_swarm_prompt("/swarming is cool"))
        self.assertFalse(_is_swarm_prompt("please run /swarm here"))
        self.assertFalse(_is_swarm_prompt("regular solo prompt"))

        # 1. Ordinary Turn 1 + Turn 2 take ZERO-injection solo fast-path for swarm hint
        p1_solo, p3_solo, st_solo1 = self._send_turn(
            eng, "let's discuss /swarm later", conv_id="", resp_conv_id="c_solo_fp"
        )
        self.assertEqual(p1_solo, "@host let's discuss /swarm later")
        self.assertEqual(p3_solo, p1_solo)
        self.assertFalse(st_solo1.swarm_triggered)
        self.assertEqual(st_solo1.swarm_hint_len, 0)
        self.assertEqual(eng.counters["swarm_hints"], 0)

        p1_solo2, p3_solo2, st_solo2 = self._send_turn(
            eng, "let's discuss /swarm later", conv_id="c_solo_fp", resp_conv_id="c_solo_fp"
        )
        self.assertEqual(p1_solo2, "let's discuss /swarm later")
        self.assertEqual(p3_solo2, "let's discuss /swarm later")
        self.assertFalse(st_solo2.has_prompt_rewrite)
        self.assertFalse(st_solo2.swarm_triggered)
        self.assertEqual(st_solo2.swarm_hint_len, 0)

        # 2. Strict ^/swarm\b on local-MCP Turn 2 injects hint cleanly in BOTH Frame 1 & Frame 3
        p1_sw2, p3_sw2, st_sw2 = self._send_turn(
            eng, "  /Swarm audit gateway", conv_id="c_solo_fp", resp_conv_id="c_solo_fp"
        )
        self.assertEqual(p1_sw2, f"{DEFAULT_SWARM_HINT}  /Swarm audit gateway")
        self.assertEqual(p3_sw2, p1_sw2)
        self.assertTrue(st_sw2.swarm_triggered)
        self.assertEqual(st_sw2.swarm_hint_len, len(DEFAULT_SWARM_HINT))
        self.assertEqual(eng.counters["swarm_hints"], 1)

        # 3. Strict ^/swarm\b on Turn 1 with /p project binding injects @host + [Project: ...] + [Swarm: ...]
        p1_sw1, p3_sw1, st_sw1 = self._send_turn(
            eng, "/p my-app /swarm run checks", conv_id="", resp_conv_id="c_sw_proj"
        )
        self.assertTrue(p1_sw1.startswith(f"@host [Project: my-app | dir: {app_dir}"))
        self.assertIn(DEFAULT_SWARM_HINT, p1_sw1)
        self.assertTrue(p1_sw1.endswith(f"{DEFAULT_SWARM_HINT}/swarm run checks"))
        self.assertEqual(p3_sw1, p1_sw1)
        self.assertTrue(st_sw1.swarm_triggered)

        # 4. Non-MCP (Chat mode), !raw opt-out, and observe mode NEVER inject swarm hint
        p1_chat, p3_chat, st_chat = self._send_turn(
            eng, "/swarm explain swarms", conv_id="", resp_conv_id="c_sw_chat", local_tools=[]
        )
        self.assertEqual((p1_chat, p3_chat), ("/swarm explain swarms", "/swarm explain swarms"))
        self.assertFalse(st_chat.swarm_triggered)

        p1_raw, p3_raw, st_raw = self._send_turn(
            eng, "!raw /swarm verbatim", conv_id="", resp_conv_id="c_sw_raw"
        )
        self.assertEqual((p1_raw, p3_raw), ("/swarm verbatim", "/swarm verbatim"))
        self.assertFalse(st_raw.swarm_triggered)

        obs_eng = self._make_engine(mode="observe", memory_db_path=db_path)
        p1_obs, p3_obs, st_obs = self._send_turn(
            obs_eng, "/swarm observe", conv_id="", resp_conv_id="c_sw_obs"
        )
        self.assertEqual((p1_obs, p3_obs), ("/swarm observe", "/swarm observe"))
        self.assertFalse(st_obs.swarm_triggered)

        # 5. Optional disable via BridgeConfig(swarm_hint="") or env FAST_HOST_BRIDGE_SWARM_HINT=0
        with mock.patch.dict(os.environ, {"FAST_HOST_BRIDGE_SWARM_HINT": "0"}):
            cfg_off = BridgeConfig.from_env()
            self.assertEqual(cfg_off.swarm_hint, "")
        eng_off = BridgeEngine(
            BridgeConfig(
                mode="smart",
                mention="@host ",
                swarm_hint="",
                log_path=self.td / "bridge_off.jsonl",
                state_path=self.td / "state_off.json",
                memory_db_path=db_path,
                chat_info_store_path=self.td / "no_chat_info.store",
            )
        )
        p1_off, p3_off, st_off = self._send_turn(
            eng_off, "/swarm disabled", conv_id="", resp_conv_id="c_sw_off"
        )
        self.assertEqual((p1_off, p3_off), ("@host /swarm disabled", "@host /swarm disabled"))
        self.assertFalse(st_off.swarm_triggered)

    def test_optional_pending_scope_isolation_and_legacy_fallback(self) -> None:
        db_path, _, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", memory_db_path=db_path)

        self.assertEqual(make_pending_new_chat_key(""), PENDING_NEW_CHAT_CONV_ID)
        self.assertEqual(make_pending_new_chat_key("win-1"), "__pending_new_chat__:win-1")
        self.assertEqual(make_pending_new_chat_key("bad scope/!"), PENDING_NEW_CHAT_CONV_ID)
        self.assertTrue(is_pending_new_chat_key(PENDING_NEW_CHAT_CONV_ID))
        self.assertTrue(is_pending_new_chat_key("__pending_new_chat__:win-1"))
        self.assertFalse(is_pending_new_chat_key("c_12345678"))

        # Arm scoped win-1 -> my-app and win-2 -> web-ui simultaneously
        eng._set_conv_project("", "my-app", pending_scope="win-1")
        eng._set_conv_project("", "web-ui", pending_scope="win-2")

        # Flow with scope win-1 consumes ONLY win-1 pending key, leaving win-2 intact
        st1 = FlowDecision(flow_id=eng.next_flow_id(), pending_scope="win-1")
        eng.decide_and_rewrite_request_frame(_build_req_frame1("hello win1", conv_id=""), st1)
        self.assertEqual(st1.pending_project_slug, "my-app")
        self.assertEqual(st1.pending_project_key, "__pending_new_chat__:win-1")
        eng.observe_response_frame(_build_resp_early_conv("c_win1_01"), st1)
        eng.observe_response_frame(_build_resp_chunk("c_win1_01", final=True), st1)
        self.assertEqual(eng._lookup_conv_project("c_win1_01"), "my-app")
        self.assertEqual(eng._lookup_conv_project("", pending_scope="win-1"), "")
        self.assertEqual(eng._lookup_conv_project("", pending_scope="win-2"), "web-ui")

        # Unscoped Turn 1 MUST NOT steal win-2's scoped pending key -> stays standalone!
        st_unscoped = FlowDecision(flow_id=eng.next_flow_id())
        eng.decide_and_rewrite_request_frame(_build_req_frame1("casual chat", conv_id=""), st_unscoped)
        self.assertEqual(st_unscoped.pending_project_slug, "")
        eng.observe_response_frame(_build_resp_early_conv("c_casual_01"), st_unscoped)
        eng.observe_response_frame(_build_resp_chunk("c_casual_01", final=True), st_unscoped)
        self.assertEqual(eng._lookup_conv_project("c_casual_01"), "")
        self.assertEqual(eng._lookup_conv_project("", pending_scope="win-2"), "web-ui")

        # Scoped flow falls back cleanly to legacy __pending_new_chat__ when its own scope has none
        eng._set_conv_project("", "my-app")
        self.assertEqual(eng._lookup_conv_project("", pending_scope="win-3"), "my-app")

    def test_privacy_zero_prompt_title_or_pii_in_jsonl_and_state_json_on_swarm_and_title_updates(self) -> None:
        db_path, _, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", memory_db_path=db_path)
        secret_prompt = "PRIVATE_USER_PROMPT_TOKEN_XYZ_9911"
        secret_title = "PRIVATE_CHAT_TITLE_PII_8822"
        secret_email = "alice.secret@example.com"

        self._send_turn(
            eng,
            f"/swarm {secret_prompt} {secret_email}",
            conv_id="",
            resp_conv_id="c_priv_swarm_01",
        )
        # Also simulate streaming titleUpdate with sensitive title
        st_t = FlowDecision(flow_id=eng.next_flow_id())
        st_t.conv_id = "c_priv_swarm_01"
        title_frame = encode_ld_field(
            1003,
            encode_ld_field(
                1,
                encode_ld_field(4, encode_ld_field(1, secret_title.encode("utf-8"))),
            ),
        )
        eng.observe_response_frame(title_frame, st_t)
        eng.write_state_snapshot()

        log_text = (self.td / "bridge.jsonl").read_text(encoding="utf-8")
        state_text = (self.td / "state.json").read_text(encoding="utf-8")
        for forbidden in (secret_prompt, secret_title, secret_email):
            self.assertNotIn(forbidden, log_text)
            self.assertNotIn(forbidden, state_text)
        # Verify JSONL records remain valid JSON and include swarm counters without prompt content
        recs = [json.loads(ln) for ln in log_text.splitlines() if ln.strip()]
        f1_recs = [r for r in recs if r.get("event") == "pq_frame1"]
        self.assertTrue(f1_recs and f1_recs[-1]["swarm_triggered"] is True)
        self.assertEqual(f1_recs[-1]["swarm_hint_len"], len(DEFAULT_SWARM_HINT))

    def test_skill_size_invariants_critical_local_rule_and_skills_sync(self) -> None:
        import sync_gemini_local_mcp as sync

        # 1. CRITICAL_LOCAL_RULE <= 400 UTF-8 bytes
        self.assertLessEqual(len(sync.CRITICAL_LOCAL_RULE.encode("utf-8")), 400)

        # 2. Primary SKILL.md < 1800 bytes and preserves all keyword/exclusion invariants
        repo_root = Path(__file__).resolve().parent.parent
        primary_skill = repo_root / "skills/proactive-tool-subagent-execution/SKILL.md"
        raw = primary_skill.read_bytes()
        text = raw.decode("utf-8")
        self.assertLess(len(raw), 1800)
        for required in ("memory_index", "output_search", "@host", "send_message", "batch(parallel=True)", "agent_id"):
            self.assertIn(required, text)
        for excluded in ("Load ego-browser", "intent"):
            self.assertNotIn(excluded, text)

        # 3. All repo skills/* have zero personal paths/secrets and are discovered cleanly
        discovered = sync.discover_repo_skills(repo_root / "skills")
        names = [d["name"] for d in discovered]
        self.assertIn("proactive-tool-subagent-execution", names)
        self.assertIn("scoped-memory", names)
        self.assertIn("ego-browser", names)
        for item in discovered:
            content = Path(item["path"]).read_text(encoding="utf-8")
            self.assertNotIn("/Users/", content)
            self.assertNotIn("Bearer ", content)

        # 4. sync_skills atomically syncs managed skills, preserves external symlinks, and supports dry_run
        target_skills = self.td / "gemini_skills"
        target_skills.mkdir()
        ext_src = self.td / "external_ego_plugin"
        ext_src.mkdir()
        (ext_src / "SKILL.md").write_text("external-plugin-managed", encoding="utf-8")
        (target_skills / "ego-browser").symlink_to(ext_src)

        pre = sync.audit_skills(repo_root / "skills", target_skills)
        self.assertFalse(pre["in_sync"])
        self.assertIn("ego-browser", pre["external_symlinks"])
        self.assertIn("proactive-tool-subagent-execution", pre["missing_skills"])
        self.assertIn("scoped-memory", pre["missing_skills"])

        dry = sync.sync_skills(repo_root / "skills", target_skills, dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertFalse((target_skills / "scoped-memory" / "SKILL.md").exists())
        self.assertIn("ego-browser", dry["skipped_symlinks"])

        res = sync.sync_skills(repo_root / "skills", target_skills, dry_run=False)
        self.assertTrue(res["ok"])
        self.assertIn("proactive-tool-subagent-execution", res["synced"])
        self.assertIn("scoped-memory", res["synced"])
        self.assertIn("ego-browser", res["skipped_symlinks"])
        # External symlink target MUST remain completely untouched
        self.assertEqual((ext_src / "SKILL.md").read_text(encoding="utf-8"), "external-plugin-managed")
        self.assertTrue((target_skills / "ego-browser").is_symlink())
        # Second sync is a clean no-op
        res2 = sync.sync_skills(repo_root / "skills", target_skills, dry_run=False)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["synced"], [])
        self.assertIn("proactive-tool-subagent-execution", res2["unchanged"])
        self.assertIn("scoped-memory", res2["unchanged"])
        self.assertTrue(res2["post_audit"]["in_sync"])

        # 5. Dynamic registry / tool-list support without hardcoded tool count assumptions
        reg_names = sync.get_registry_tool_names()
        if reg_names is not None:
            self.assertEqual(reg_names, sorted(reg_names))
            self.assertGreater(len(reg_names), 0)
            reg_tools = sync.load_registry_tools()
            self.assertEqual(sorted(t["name"] for t in reg_tools), reg_names)
            ops = json.loads(sync.build_coredata_ops_blob(reg_tools))
            self.assertEqual(len(ops), len(reg_tools))

    def test_cont_wire_schema_sniffer_privacy_zero_plaintext_leak(self) -> None:
        secret_tok = "SUPER_SECRET_OAUTH_TOKEN_774411"
        secret_title = "PRIVATE_CONT_PAYLOAD_TEXT_9988"
        # Build a realistic continuation_frame (f1000 without prompt1) containing secret strings
        inner_cont = (
            encode_ld_field(46, encode_ld_field(1, b"c_cont_sniff_01"))
            + encode_ld_field(99, secret_tok.encode("utf-8"))
            + encode_ld_field(100, secret_title.encode("utf-8"))
            + encode_varint_field(47, 123456789)
        )
        cont_payload = encode_ld_field(1000, encode_ld_field(1001, encode_ld_field(1, inner_cont)))

        cfg = BridgeConfig(
            mode="smart",
            mention="@host ",
            log_path=self.td / "sniff.jsonl",
            state_path=self.td / "sniff_state.json",
            memory_db_path=self.td / "memory.db",
            chat_info_store_path=self.td / "no_chat_info.store",
            dump_cont_wire_schema=True,
        )
        eng = BridgeEngine(cfg)
        st = FlowDecision(flow_id=eng.next_flow_id())
        out_payload, changed = eng.decide_and_rewrite_request_frame(cont_payload, st)
        self.assertFalse(changed)
        self.assertEqual(out_payload, cont_payload)
        self.assertEqual(st.reason, "continuation_frame")

        log_text = (self.td / "sniff.jsonl").read_text(encoding="utf-8")
        state_text = (self.td / "sniff_state.json").read_text(encoding="utf-8")
        for secret in (secret_tok, secret_title, "123456789", "c_cont_sniff_01"):
            self.assertNotIn(secret, log_text)
        self.assertNotIn(secret_tok, state_text)
        self.assertNotIn(secret_title, state_text)

        recs = [json.loads(ln) for ln in log_text.splitlines() if ln.strip()]
        schema_recs = [r for r in recs if r.get("event") == "cont_wire_schema"]
        self.assertEqual(len(schema_recs), 1)
        schema = schema_recs[0]["schema"]
        self.assertIn("1000", schema)
        self.assertEqual(schema["1000"]["wt"], 2)
        self.assertIn("1001", schema["1000"]["children"])
        inner_schema = schema["1000"]["children"]["1001"]["children"]["1"]["children"]
        # Plaintext leaf fields emit ONLY wt + len (zero text!)
        self.assertEqual(inner_schema["99"], {"wt": 2, "len": len(secret_tok)})
        self.assertEqual(inner_schema["100"], {"wt": 2, "len": len(secret_title)})
        self.assertEqual(inner_schema["47"]["wt"], 0)
        self.assertNotIn("value", inner_schema["47"])

    def test_vision_fhm_media_path_security_validation_traversal_symlink_magic_oversize(self) -> None:
        valid_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        valid_webp = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24
        valid_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 24

        # 1. Path traversal & outside-/tmp rejections
        for bad in (
            "/tmp/fhm-media-../../etc/passwd",
            "/etc/passwd",
            "/tmp/other-12345678.png",
            "/tmp/fhm-media-short.png",
            "/tmp/fhm-media-12345678abcd.gif",
            "/tmp/fhm-media-12345678abcd.png\x00.txt",
            "/var/tmp/fhm-media-12345678abcd.png",
        ):
            loaded, err = validate_and_load_fhm_media(bad)
            self.assertIsNone(loaded, bad)
            self.assertEqual(err, "invalid_path", bad)

        # 2. Symlink rejection (even with valid /tmp/fhm-media-... filename!)
        secret_file = self.td / "secret.png"
        secret_file.write_bytes(valid_png)
        sym_path = self._register_tmp_fhm_media("symtest", "png")
        os.symlink(str(secret_file), sym_path)
        loaded_sym, err_sym = validate_and_load_fhm_media(sym_path)
        self.assertIsNone(loaded_sym)
        self.assertEqual(err_sym, "symlink_rejected")

        # 3. Magic-byte mismatch rejection (text disguised as .png)
        bad_magic_path = self._register_tmp_fhm_media("badmag", "png")
        Path(bad_magic_path).write_bytes(b"NOT A PNG FILE AT ALL")
        os.chmod(bad_magic_path, 0o600)
        loaded_mag, err_mag = validate_and_load_fhm_media(bad_magic_path)
        self.assertIsNone(loaded_mag)
        self.assertEqual(err_mag, "magic_mismatch")

        # 4. Oversize (> 512KB) rejection
        big_path = self._register_tmp_fhm_media("bigimg", "png")
        Path(big_path).write_bytes(valid_png + b"\x00" * (MAX_VISION_MEDIA_BYTES + 16))
        os.chmod(big_path, 0o600)
        loaded_big, err_big = validate_and_load_fhm_media(big_path)
        self.assertIsNone(loaded_big)
        self.assertEqual(err_big, "oversize")

        # 5. Valid WebP / PNG / JPEG load cleanly
        for ext, data, expected_mime in (
            ("webp", valid_webp, "image/webp"),
            ("png", valid_png, "image/png"),
            ("jpg", valid_jpeg, "image/jpeg"),
        ):
            vp = self._register_tmp_fhm_media(f"valid{ext}", ext)
            Path(vp).write_bytes(data)
            os.chmod(vp, 0o600)
            loaded, err = validate_and_load_fhm_media(vp)
            self.assertEqual(err, "")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded[0], data)
            self.assertEqual(loaded[1], expected_mime)
            self.assertEqual(loaded[2], os.path.basename(vp))

    def test_vision_native_binary_injection_process_query_execute_remote_tools_and_failsafe(self) -> None:
        valid_webp = b"RIFF\x20\x00\x00\x00WEBP" + b"\xaa\xbb\xcc\xdd" * 5
        valid_png = b"\x89PNG\r\n\x1a\n" + b"\x11\x22\x33\x44" * 6

        def _build_fn_resp(name: str, call_id: str, json_text: str, extra_f99: bytes = b"\xbe\xef") -> bytes:
            # Beyond_Struct: f1 = map entry { f1="result", f2={ f3=json_text } }
            map_entry = encode_ld_field(1, b"result") + encode_ld_field(2, encode_ld_field(3, json_text.encode("utf-8")))
            struct_msg = encode_ld_field(1, map_entry)
            return (
                encode_ld_field(1, name.encode("utf-8"))
                + encode_ld_field(2, call_id.encode("utf-8"))
                + encode_ld_field(3, struct_msg)
                + encode_ld_field(99, extra_f99)
            )

        # Default BridgeConfig disables experimental f11 vision_inject (Google backend drops f11 on custom_local_mcp__*)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FAST_HOST_BRIDGE_VISION_INJECT", None)
            self.assertFalse(BridgeConfig.from_env().vision_inject)
        eng = self._make_engine(mode="smart", vision_inject=True)

        # --- Case 1: ProcessQuery mid-stream RobinOpResultStream (f1011.f1.f1002.f1[]) ---
        webp_path = self._register_tmp_fhm_media("pqtest", "webp")
        Path(webp_path).write_bytes(valid_webp)
        os.chmod(webp_path, 0o600)

        fn_non_img = _build_fn_resp("custom_local_mcp__host:fs", "call_1", '{"ok": true, "lines": 5}')
        fn_img = _build_fn_resp(
            "custom_local_mcp__host:fs",
            "call_2",
            json.dumps({"ok": True, "_fhm_media_path": webp_path, "_fhm_media_mime": "image/webp"}),
            extra_f99=b"\xca\xfe\xba\xbe",
        )
        cfr = encode_ld_field(1, fn_non_img) + encode_ld_field(1, fn_img)
        pq_robin_op_frame = encode_ld_field(1011, encode_ld_field(1, encode_ld_field(1002, cfr)))

        st_pq = FlowDecision(flow_id=eng.next_flow_id())
        st_pq.frame1_seen = True
        st_pq.frame3_applied = True
        framer_pq = ProcessQueryRequestFramer(eng, st_pq)
        wire_in = encode_grpc_frame(pq_robin_op_frame, compressed=True)
        wire_out = framer_pq(wire_in)
        self.assertIsInstance(wire_out, bytes)
        assert isinstance(wire_out, bytes)
        _, decoded_pq = _unpack_single_frame(wire_out)

        # Verify untouched fn_non_img stayed untouched and fn_img gained f4 -> UserQueryAttachment -> f11 FileRawContents
        fn_resps = get_all_bytes_at_path(decoded_pq, PATH_PQ_ROBIN_OP_FN_RESPONSES)
        self.assertEqual(len(fn_resps), 2)
        self.assertEqual(get_all_bytes_at_path(fn_resps[0], (4,)), [])
        self.assertEqual(get_bytes_at_path(fn_resps[1], (99,)), b"\xca\xfe\xba\xbe")
        atts = get_all_bytes_at_path(fn_resps[1], (4,))
        self.assertEqual(len(atts), 1)
        self.assertEqual(get_str_at_path(atts[0], (2,)), os.path.basename(webp_path))
        raw_contents = get_bytes_at_path(atts[0], (11,))
        self.assertIsNotNone(raw_contents)
        assert raw_contents is not None
        self.assertEqual(get_bytes_at_path(raw_contents, (1,)), valid_webp)
        self.assertEqual(get_str_at_path(raw_contents, (2,)), "image/webp")
        self.assertEqual(get_varint_at_path(raw_contents, (3,)), FILE_SOURCE_TOOL_GENERATED)
        # Temp file MUST remain on disk (TTL GC handled by tools/media.py after 20 min) so client:view_file can read it!
        self.assertTrue(os.path.exists(webp_path))
        self.assertEqual(eng.counters["vision_injected"], 1)

        # --- Case 2: ExecuteRemoteToolsRequest (f2.f1[]) via ToolResultVisionFramer ---
        png_path = self._register_tmp_fhm_media("ertest", "png")
        Path(png_path).write_bytes(valid_png)
        os.chmod(png_path, 0o600)

        ert_fn = _build_fn_resp(
            "custom_local_mcp__host:ego",
            "call_3",
            json.dumps({"ok": True, "_fhm_media_path": png_path, "_fhm_media_mime": "image/png"}),
        )
        ert_req = encode_ld_field(2, encode_ld_field(1, ert_fn))
        bridge = GeminiRpcBridge(eng.config)
        ert_flow = types.SimpleNamespace(
            request=types.SimpleNamespace(
                pretty_host="robinfrontend-pa.googleapis.com",
                path=EXECUTE_REMOTE_TOOLS_PATH,
                headers={"content-length": "999"},
                stream=False,
            ),
            metadata={},
        )
        bridge.requestheaders(ert_flow)
        self.assertIsInstance(ert_flow.request.stream, ToolResultVisionFramer)
        self.assertNotIn("content-length", ert_flow.request.headers)

        ert_out = ert_flow.request.stream(encode_grpc_frame(ert_req, compressed=False))
        self.assertIsInstance(ert_out, bytes)
        assert isinstance(ert_out, bytes)
        _, decoded_ert = _unpack_single_frame(ert_out)
        ert_atts = get_all_bytes_at_path(decoded_ert, (*PATH_EXEC_REMOTE_FN_RESPONSES, 4))
        self.assertEqual(len(ert_atts), 1)
        self.assertEqual(get_bytes_at_path(ert_atts[0], (11, 1)), valid_png)
        self.assertEqual(get_str_at_path(ert_atts[0], (11, 2)), "image/png")
        self.assertEqual(get_varint_at_path(ert_atts[0], (11, 3)), FILE_SOURCE_TOOL_GENERATED)
        self.assertTrue(os.path.exists(png_path))

        # Verify privacy: JSONL log contains ZERO file paths or image bytes
        log_text = (self.td / "bridge.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(webp_path, log_text)
        self.assertNotIn(png_path, log_text)
        self.assertNotIn("fhm-media-", log_text)

        # --- Case 3: Fail-safe passthrough on malformed protobuf / bad path ---
        malformed_with_marker = b"\xff\xff\xff\xff_fhm_media_path:/tmp/fhm-media-12345678abcd.png\x80\x80"
        mal_out, mal_meta, mal_skips = inject_vision_attachments_into_payload(
            malformed_with_marker, (PATH_PQ_ROBIN_OP_FN_RESPONSES,)
        )
        self.assertEqual(mal_out, malformed_with_marker)
        self.assertEqual(mal_meta, [])
        self.assertTrue(mal_skips and mal_skips[0].startswith("parse_error:"))

        # Traversal path inside valid frame -> original bytes returned untouched & vision_inject_skipped logged
        trav_fn = _build_fn_resp(
            "custom_local_mcp__host:fs",
            "call_4",
            '{"ok": true, "_fhm_media_path": "/tmp/fhm-media-../../etc/passwd"}',
        )
        trav_req = encode_ld_field(2, encode_ld_field(1, trav_fn))
        trav_wire = encode_grpc_frame(trav_req, compressed=False)
        trav_out = ert_flow.request.stream(trav_wire)
        self.assertEqual(trav_out, trav_wire)
        self.assertGreaterEqual(bridge.engine.counters["vision_skipped"], 1)

        # Verify verified constants match binary RE coordinates
        self.assertEqual(PATH_CONT_INLINE_MEDIA, (1011, 1, 1002, 1, 4, 11))
        self.assertEqual(PATH_EXEC_DEVICE_ROBIN_OP_FN_RESPONSES, (2, 1002, 1))
        self.assertEqual(PATH_EXEC_DEVICE_TOOL_FN_RESPONSES, (3, 1))

    def test_pq_title_update_dedup_pq_flow_error_and_mihomo_reattach_busy_cleanup(self) -> None:
        db_path, _, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", memory_db_path=db_path)

        # 1. Deduplicate pq_title_update: 10 identical chunks -> 1 DB write & 1 log event
        st = FlowDecision(flow_id=eng.next_flow_id())
        st.conv_id = "c_dedup_title_01"
        title_text = "Stable Stream Title"
        title_frame = encode_ld_field(
            1003,
            encode_ld_field(
                1,
                encode_ld_field(4, encode_ld_field(1, title_text.encode("utf-8"))),
            ),
        )
        with mock.patch.object(eng, "upsert_conv_catalog", wraps=eng.upsert_conv_catalog) as spy_upsert:
            for _ in range(10):
                eng.observe_response_frame(title_frame, st)
            self.assertEqual(spy_upsert.call_count, 1)

            # A genuinely updated title DOES write & log once more
            new_title_frame = encode_ld_field(
                1003,
                encode_ld_field(
                    1,
                    encode_ld_field(4, encode_ld_field(1, b"Refined Stream Title")),
                ),
            )
            for _ in range(5):
                eng.observe_response_frame(new_title_frame, st)
            self.assertEqual(spy_upsert.call_count, 2)

        self.assertEqual(eng.counters["conv_title_updates"], 2)
        eng.write_state_snapshot()
        log_text = (self.td / "bridge.jsonl").read_text(encoding="utf-8")
        state_text = (self.td / "state.json").read_text(encoding="utf-8")
        pq_tu_evs = [json.loads(ln) for ln in log_text.splitlines() if json.loads(ln).get("event") == "pq_title_update"]
        self.assertEqual(len(pq_tu_evs), 2)
        # Strict privacy: cached titles MUST NOT leak into bridge.jsonl or state.json
        for title_s in (title_text, "Refined Stream Title"):
            self.assertNotIn(title_s, log_text)
            self.assertNotIn(title_s, state_text)

        # 2. pq_flow_error clears busy_conv_ids AND always logs sanitized non-empty reason + error
        bridge = GeminiRpcBridge(eng.config)
        st_err1 = FlowDecision(flow_id=bridge.engine.next_flow_id())
        st_err1.conv_id = "c_err_zombie_1"
        st_err1.reason = "turn1"
        bridge.engine.mark_flow_in_flight(st_err1.flow_id, conv_id=st_err1.conv_id)
        self.assertIn("c_err_zombie_1", bridge.engine.get_busy_conv_ids())

        flow_cancel = types.SimpleNamespace(
            metadata={"bridge_state": st_err1},
            error=types.SimpleNamespace(msg="RECV_PING in state CLOSED\n270s CANCEL"),
        )
        bridge.error(flow_cancel)
        self.assertEqual(bridge.engine.get_busy_conv_ids(), [])

        # Also test empty flow.error + empty state.reason -> still emits non-empty reason & error
        st_err2 = FlowDecision(flow_id=bridge.engine.next_flow_id())
        st_err2.conv_id = "c_err_zombie_2"
        st_err2.reason = ""
        bridge.engine.mark_flow_in_flight(st_err2.flow_id, conv_id=st_err2.conv_id)
        bridge.error(types.SimpleNamespace(metadata={"bridge_state": st_err2}, error=None))
        self.assertEqual(bridge.engine.get_busy_conv_ids(), [])

        snap_after_err = json.loads((self.td / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(snap_after_err["busy_conv_ids"], [])
        err_evs = [
            json.loads(ln)
            for ln in (self.td / "bridge.jsonl").read_text(encoding="utf-8").splitlines()
            if json.loads(ln).get("event") == "pq_flow_error"
        ]
        self.assertEqual(len(err_evs), 2)
        self.assertEqual(err_evs[0]["reason"], "turn1")
        self.assertIn("RECV_PING in state CLOSED", err_evs[0]["error"])
        self.assertNotIn("\n", err_evs[0]["error"])
        self.assertTrue(err_evs[1]["reason"])
        self.assertTrue(err_evs[1]["error"])

        # 3. mihomo_reattach preserves healthy fresh in-flight flows while pruning stale (>600s) zombies
        healthy_fid = eng.next_flow_id()
        stale_fid = eng.next_flow_id()
        eng.mark_flow_in_flight(healthy_fid, conv_id="c_mihomo_healthy_1")
        eng.mark_flow_in_flight(stale_fid, conv_id="c_mihomo_zombie_9")
        eng.in_flight_flows[stale_fid]["started_ts"] = time.time() - (IN_FLIGHT_STALE_TTL_SEC + 30.0)
        eng.write_state_snapshot()
        self.assertEqual(eng.get_busy_conv_ids(), ["c_mihomo_healthy_1"])

        # Re-seed stale zombie right before reattach to prove reattach prunes stale without wiping healthy
        eng.in_flight_flows[stale_fid] = {
            "conv_id": "c_mihomo_zombie_9",
            "started_ts": time.time() - (IN_FLIGHT_STALE_TTL_SEC + 30.0),
        }

        sock_td = tempfile.TemporaryDirectory(dir="/tmp", prefix="mhm2_")
        self.addCleanup(sock_td.cleanup)
        sock_path = str(Path(sock_td.name) / "m.sock")

        class _H(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/proxies/GEMINI_BRIDGE_8899/delay"):
                    body = json.dumps({"delay": 42}).encode()
                elif self.path == "/connections":
                    body = json.dumps({
                        "connections": [
                            {"id": "stale-z-1", "metadata": {"process": "Gemini", "host": "robinfrontend-pa.googleapis.com"}, "chains": ["DIRECT"]},
                        ]
                    }).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self) -> None:
                self.send_response(204)
                self.end_headers()

        class _US(socketserver.UnixStreamServer):
            allow_reuse_address = True

        srv = _US(sock_path, _H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            evicted, delay_ms = reattach_mihomo_bridge(eng, sock_path=sock_path)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

        self.assertEqual((evicted, delay_ms), (1, 42))
        self.assertEqual(eng.get_busy_conv_ids(), ["c_mihomo_healthy_1"])
        snap_post_mhm = json.loads((self.td / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(snap_post_mhm["busy_conv_ids"], ["c_mihomo_healthy_1"])
        # Precisely clearing evicted flow by flow_id removes it cleanly
        self.assertTrue(eng.clear_flow_in_flight(healthy_fid))
        self.assertEqual(eng.get_busy_conv_ids(), [])

    def test_upstream_proxy_probe_scutil_fallback_and_recovery(self) -> None:
        # 1. Mode spec parser & scutil parser (never selects bridge self port 8899)
        self.assertEqual(
            parse_upstream_mode_spec("upstream:http://127.0.0.1:7897"),
            ("http", "127.0.0.1", 7897, ""),
        )
        self.assertEqual(
            parse_upstream_mode_spec("upstream:http://127.0.0.1:7897@127.0.0.1:8899"),
            ("http", "127.0.0.1", 7897, "@127.0.0.1:8899"),
        )
        self.assertIsNone(parse_upstream_mode_spec("regular"))

        scutil_self_only = """
        <dictionary> {
          HTTPEnable : 1
          HTTPPort : 8899
          HTTPProxy : 127.0.0.1
          HTTPSEnable : 1
          HTTPSPort : 8899
          HTTPSProxy : 127.0.0.1
        }
        """
        self.assertIsNone(
            parse_scutil_proxy_output(scutil_self_only, exclude={("127.0.0.1", 8899)})
        )
        scutil_alt = """
        <dictionary> {
          HTTPEnable : 1
          HTTPPort : 7890
          HTTPProxy : 127.0.0.1
          HTTPSEnable : 1
          HTTPSPort : 7891
          HTTPSProxy : 127.0.0.1
        }
        """
        self.assertEqual(
            parse_scutil_proxy_output(scutil_alt, exclude={("127.0.0.1", 8899)}),
            ("127.0.0.1", 7891),
        )

        # 2. Live TCP probe against an ephemeral local listener vs closed port
        with socketserver.TCPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as srv:
            live_port = srv.server_address[1]
            self.assertTrue(probe_upstream_proxy("127.0.0.1", live_port, timeout=0.3))
        self.assertFalse(probe_upstream_proxy("127.0.0.1", live_port, timeout=0.2))

        # 3. resolve_effective_upstream_mode: preferred -> system proxy -> direct regular
        mode_ok, st_ok, addr_ok = resolve_effective_upstream_mode(
            "upstream:http://127.0.0.1:7897",
            probe_fn=lambda h, p, _t: (h, p) == ("127.0.0.1", 7897),
            sys_proxy_fn=lambda **_kw: None,
        )
        self.assertEqual((mode_ok, st_ok, addr_ok), ("upstream:http://127.0.0.1:7897", "preferred_ok", ("127.0.0.1", 7897)))

        mode_sys, st_sys, addr_sys = resolve_effective_upstream_mode(
            "upstream:http://127.0.0.1:7897",
            probe_fn=lambda h, p, _t: (h, p) == ("127.0.0.1", 7891),
            sys_proxy_fn=lambda **_kw: ("127.0.0.1", 7891),
        )
        self.assertEqual((mode_sys, st_sys, addr_sys), ("upstream:http://127.0.0.1:7891", "system_proxy_fallback", ("127.0.0.1", 7891)))

        mode_dir, st_dir, addr_dir = resolve_effective_upstream_mode(
            "upstream:http://127.0.0.1:7897",
            probe_fn=lambda _h, _p, _t: False,
            sys_proxy_fn=lambda **_kw: None,
        )
        self.assertEqual((mode_dir, st_dir, addr_dir), ("regular", "direct_fallback", None))

        # 4. Dynamic fallback & automatic recovery in GeminiRpcBridge.sync_upstream_proxy_mode
        cfg = BridgeConfig(
            mode="smart",
            log_path=self.td / "up.jsonl",
            state_path=self.td / "up_state.json",
            memory_db_path=self.td / "memory.db",
            chat_info_store_path=self.td / "no_chat_info.store",
        )
        bridge = GeminiRpcBridge(cfg)
        fake_ctx = types.SimpleNamespace(
            options=types.SimpleNamespace(
                mode=["upstream:http://127.0.0.1:7897"],
                listen_host="127.0.0.1",
                listen_port=8899,
            )
        )
        # Upstream down, no system proxy -> switches to direct regular
        m1, s1 = bridge.sync_upstream_proxy_mode(
            force=True,
            ctx_obj=fake_ctx,
            probe_fn=lambda _h, _p, _t: False,
            sys_proxy_fn=lambda **_kw: None,
        )
        self.assertEqual((m1, s1), ("regular", "direct_fallback"))
        self.assertEqual(fake_ctx.options.mode, ["regular"])
        self.assertEqual(bridge.engine.counters["upstream_fallbacks"], 1)

        # Upstream comes back -> automatically recovers to upstream:http://127.0.0.1:7897!
        m2, s2 = bridge.sync_upstream_proxy_mode(
            force=True,
            ctx_obj=fake_ctx,
            probe_fn=lambda h, p, _t: (h, p) == ("127.0.0.1", 7897),
            sys_proxy_fn=lambda **_kw: None,
        )
        self.assertEqual((m2, s2), ("upstream:http://127.0.0.1:7897", "preferred_ok"))
        self.assertEqual(fake_ctx.options.mode, ["upstream:http://127.0.0.1:7897"])
        self.assertEqual(bridge.engine.counters["upstream_recoveries"], 1)

    def test_sync_skills_prunes_stale_leftover_files_and_optional_symlink_replace(self) -> None:
        import sync_gemini_local_mcp as sync

        repo_root = Path(__file__).resolve().parent.parent
        target_skills = self.td / "skills_clean"
        target_skills.mkdir()

        # Seed managed non-symlink ego-browser dir with stale SKILL.md + leftover scripts/dirs
        ego_dir = target_skills / "ego-browser"
        (ego_dir / "scripts").mkdir(parents=True)
        (ego_dir / "references").mkdir(parents=True)
        (ego_dir / "SKILL.md").write_text("stale-old-skill", encoding="utf-8")
        (ego_dir / "scripts" / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (ego_dir / "references" / "old.md").write_text("old ref", encoding="utf-8")
        (ego_dir / "leftover.txt").write_text("trash", encoding="utf-8")

        pre = sync.audit_skills(repo_root / "skills", target_skills)
        self.assertFalse(pre["in_sync"])
        self.assertIn("ego-browser", pre["drifted_skills"])
        self.assertIn("ego-browser", pre["stale_files_by_skill"])
        self.assertIn("leftover.txt", pre["stale_files_by_skill"]["ego-browser"])
        self.assertIn("scripts/", pre["stale_files_by_skill"]["ego-browser"])

        # dry_run reports pruned_files without deleting anything on disk
        dry = sync.sync_skills(repo_root / "skills", target_skills, dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertIn("ego-browser", dry["pruned_files"])
        self.assertTrue((ego_dir / "scripts" / "install.sh").exists())

        # Real sync installs all 3 repo skills and prunes all stale leftover files/dirs
        res = sync.sync_skills(repo_root / "skills", target_skills, dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual(
            sorted(res["synced"]),
            ["ego-browser", "proactive-tool-subagent-execution", "scoped-memory"],
        )
        self.assertFalse((ego_dir / "scripts").exists())
        self.assertFalse((ego_dir / "references").exists())
        self.assertFalse((ego_dir / "leftover.txt").exists())
        self.assertTrue(res["post_audit"]["in_sync"])
        self.assertEqual(res["post_audit"]["stale_files_by_skill"], {})

        # Verify opt-in replace_symlinks unlinks ONLY the symlink entry and NEVER modifies the external target!
        ext_target = self.td / "ext_ego_real"
        ext_target.mkdir()
        (ext_target / "SKILL.md").write_text("external-untouched", encoding="utf-8")
        sym_skills = self.td / "skills_sym_replace"
        sym_skills.mkdir()
        (sym_skills / "ego-browser").symlink_to(ext_target)

        res_rep = sync.sync_skills(repo_root / "skills", sym_skills, replace_symlinks=True)
        self.assertTrue(res_rep["ok"])
        self.assertEqual(res_rep["replaced_symlinks"], ["ego-browser"])
        self.assertFalse((sym_skills / "ego-browser").is_symlink())
        self.assertTrue((sym_skills / "ego-browser" / "SKILL.md").is_file())
        # External target directory remains 100% untouched!
        self.assertEqual((ext_target / "SKILL.md").read_text(encoding="utf-8"), "external-untouched")

    def test_audit_skills_flags_mismatched_external_symlink_shadowed_and_matching_clean(self) -> None:
        import sync_gemini_local_mcp as sync

        repo_root = Path(__file__).resolve().parent.parent
        repo_skills = repo_root / "skills"

        # Seed managed skills cleanly in target, then replace ego-browser with mismatched external symlink
        target_skills = self.td / "skills_shadow_audit"
        target_skills.mkdir()
        sync.sync_skills(repo_skills, target_skills, dry_run=False)

        ext_mismatch = self.td / "ext_ego_mismatch"
        ext_mismatch.mkdir()
        (ext_mismatch / "SKILL.md").write_text("# divergent external ego skill\n", encoding="utf-8")
        ego_dst = target_skills / "ego-browser"
        for child in list(ego_dst.iterdir()):
            child.unlink()
        ego_dst.rmdir()
        ego_dst.symlink_to(ext_mismatch)

        aud_shadow = sync.audit_skills(repo_skills, target_skills)
        self.assertIn("ego-browser", aud_shadow["external_symlinks"])
        self.assertIn("ego-browser", aud_shadow["shadowed_symlinks"])
        self.assertEqual(aud_shadow["skills"]["ego-browser"]["status"], "shadowed")
        self.assertTrue(aud_shadow["skills"]["ego-browser"]["external_symlink"])
        self.assertEqual(
            aud_shadow["skills"]["ego-browser"]["target_realpath"],
            os.path.realpath(ext_mismatch),
        )
        self.assertTrue(aud_shadow["skills"]["ego-browser"].get("warning"))
        self.assertTrue(aud_shadow["warnings"])
        self.assertFalse(aud_shadow["all_in_sync"])
        self.assertTrue(aud_shadow["in_sync"])  # backward-compatible managed sync flag

        # External symlink pointing to identical SKILL.md bytes stays clean external_symlink (not shadowed)
        (ext_mismatch / "SKILL.md").write_bytes((repo_skills / "ego-browser" / "SKILL.md").read_bytes())
        aud_match = sync.audit_skills(repo_skills, target_skills)
        self.assertIn("ego-browser", aud_match["external_symlinks"])
        self.assertEqual(aud_match["shadowed_symlinks"], [])
        self.assertEqual(aud_match["skills"]["ego-browser"]["status"], "external_symlink")
        self.assertTrue(aud_match["all_in_sync"])

        # Broken external symlink is also flagged shadowed cleanly
        (ext_mismatch / "SKILL.md").unlink()
        aud_broken = sync.audit_skills(repo_skills, target_skills)
        self.assertIn("ego-browser", aud_broken["shadowed_symlinks"])
        self.assertEqual(aud_broken["skills"]["ego-browser"]["status"], "shadowed")
        self.assertFalse(aud_broken["all_in_sync"])

    def test_wave_b4_ephemeral_subagent_title_guard_backoff_and_client_cancel_timeout(self) -> None:
        db_path, _, _ = self._seed_project_db()
        eng = self._make_engine(mode="smart", memory_db_path=db_path)

        # 1. upsert_conv_catalog preserves BOTH title & title_source for 'ephemeral' and 'subagent' rows
        now = time.time()
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted) "
                "VALUES ('c_eph_guard_1', 'Protected Ephemeral', 1, ?, 'ephemeral', 1)",
                (now,),
            )
            conn.execute(
                "INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted) "
                "VALUES ('c_sub_guard_2', 'Protected Subagent', 1, ?, 'subagent', 1)",
                (now,),
            )
            conn.commit()
        # Attempt to overwrite both with catalog title_source -> titles, title_source, and is_deleted MUST stay intact
        eng.upsert_conv_catalog(
            [
                {"conv_id": "c_eph_guard_1", "title": "Overwrite Attempt 1", "is_agent_chat": True, "updated_epoch": now + 5},
                {"conv_id": "c_sub_guard_2", "title": "Overwrite Attempt 2", "is_agent_chat": True, "updated_epoch": now + 5},
            ],
            title_source="catalog",
        )
        with sqlite3.connect(str(db_path)) as conn:
            rows = dict(
                conn.execute(
                    "SELECT conv_id, title || '|' || title_source || '|' || is_deleted FROM conv_catalog WHERE conv_id IN ('c_eph_guard_1', 'c_sub_guard_2')"
                ).fetchall()
            )
        self.assertEqual(rows["c_eph_guard_1"], "Protected Ephemeral|ephemeral|1")
        self.assertEqual(rows["c_sub_guard_2"], "Protected Subagent|subagent|1")

        # 2. pq_title_update failure backoff (10s negative cache prevents per-chunk retry storms)
        st = FlowDecision(flow_id=eng.next_flow_id())
        st.conv_id = "c_backoff_01"
        title_frame = encode_ld_field(
            1003,
            encode_ld_field(1, encode_ld_field(4, encode_ld_field(1, b"Flaky DB Title"))),
        )
        with mock.patch.object(eng, "upsert_conv_catalog", return_value=0) as fail_spy:
            for _ in range(6):
                eng.observe_response_frame(title_frame, st)
            # Only 1 attempt made before cooldown kicked in!
            self.assertEqual(fail_spy.call_count, 1)

        # Once cooldown expires, next chunk retries and succeeds
        eng._title_sync_fail_until["c_backoff_01"] = time.monotonic() - 1.0
        eng.observe_response_frame(title_frame, st)
        self.assertEqual(eng.counters["conv_title_updates"], 1)

        # 3. ~270s stream reset by client (CANCEL) classifies as pq_client_cancel_timeout
        bridge = GeminiRpcBridge(eng.config)
        st_cancel = FlowDecision(flow_id=bridge.engine.next_flow_id())
        st_cancel.conv_id = "c_cancel_270s"
        st_cancel.reason = "turn1"
        st_cancel.started_at = time.time() - 270.0
        bridge.engine.mark_flow_in_flight(st_cancel.flow_id, conv_id=st_cancel.conv_id)
        bridge.error(
            types.SimpleNamespace(
                metadata={"bridge_state": st_cancel},
                error=types.SimpleNamespace(msg="stream reset by client (CANCEL)"),
            )
        )
        self.assertEqual(bridge.engine.get_busy_conv_ids(), [])
        evs = [json.loads(ln) for ln in (self.td / "bridge.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        cancel_evs = [e for e in evs if e.get("event") == "pq_client_cancel_timeout"]
        self.assertEqual(len(cancel_evs), 1)
        self.assertGreaterEqual(cancel_evs[0].get("elapsed_ms", 0), 240_000.0)


if __name__ == "__main__":
    unittest.main()
