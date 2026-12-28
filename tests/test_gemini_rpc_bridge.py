"""Unit tests for gateway/gemini_rpc_bridge.py."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import struct
import tempfile
import threading
import types
import unittest
from unittest import mock

from gateway.gemini_rpc_bridge import (
    BridgeConfig,
    BridgeEngine,
    COMPACTION_MARKERS,
    FlowDecision,
    GeminiRpcBridge,
    LIST_CONVERSATIONS_SUFFIX,
    LOG_KEEP_LINES,
    LOG_MAX_BYTES,
    PATH_REG_LOCAL_TOOLS,
    PATH_REQ1_CONV_ID,
    PATH_REQ1_LOCAL_TOOLS,
    PATH_REQ1_PROMPT,
    PATH_REQ3_PROMPT,
    PENDING_NEW_CHAT_CONV_ID,
    ProcessQueryRequestFramer,
    ProcessQueryResponseObserver,
    RegisterDeviceRequestFramer,
    SIDEBAR_SELECTED_PROJECT_KEY,
    decode_grpc_payload,
    decode_varint,
    encode_grpc_frame,
    encode_ld_field,
    encode_varint,
    encode_varint_field,
    format_project_header,
    get_all_bytes_at_path,
    get_str_at_path,
    get_varint_at_path,
    inject_user_feature_gates,
    parse_list_conversations_response,
    parse_wire_fields,
    reattach_mihomo_bridge,
    rewrite_bytes_at_path,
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

    def tearDown(self) -> None:
        self._td.cleanup()

    def _make_engine(
        self,
        mode: str = "smart",
        reanchor_turns: int = 0,
        mention: str = "@host ",
        memory_db_path: Path | None = None,
    ) -> BridgeEngine:
        cfg = BridgeConfig(
            mode=mode,
            mention=mention,
            reanchor_turns=reanchor_turns,
            log_path=self.td / "bridge.jsonl",
            state_path=self.td / "state.json",
            memory_db_path=memory_db_path if memory_db_path is not None else (self.td / "memory.db"),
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
        # Cloud subagent turn without local MCP arms reanchor
        self._send_turn(eng, "t2", conv_id="c_sub", resp_conv_id="c_sub", resp_raw_marker=b"invoke_subagent")
        self.assertTrue(eng.conversations["c_sub"].needs_reanchor)
        self.assertEqual(eng.counters["subagent_fallbacks"], 1)
        p1, p3, st3 = self._send_turn(eng, "t3", conv_id="c_sub", resp_conv_id="c_sub")
        self.assertEqual((p1, p3), ("@host t3", "@host t3"))
        self.assertEqual(st3.reason, "needs_reanchor")

        # lookup_skills mentioning invoke_subagent must NOT false-trigger
        self._send_turn(
            eng,
            "t4",
            conv_id="c_sub",
            resp_conv_id="c_sub",
            resp_lookup_skill="Never delegate local work to invoke_subagent",
        )
        self.assertFalse(eng.conversations["c_sub"].needs_reanchor)

        # Expanded native markers (e.g. client:grep_search) also arm reanchor
        self._send_turn(eng, "t5", conv_id="c_sub", resp_conv_id="c_sub", resp_raw_marker=b"client:grep_search")
        self.assertTrue(eng.conversations["c_sub"].needs_reanchor)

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
            (PENDING_NEW_CHAT_CONV_ID, "my-app", 1.0),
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

        # Turn 1 (no __pending_new_chat__): inherits sidebar_selected_project on Frame 1 & Frame 3
        prompt1 = "  SECRET_SIDEBAR_PROMPT\nwith   multiple   lines exceeding forty chars total  "
        expected_snippet = "SECRET_SIDEBAR_PROMPT with multiple line"
        self.assertEqual(len(expected_snippet), 40)
        p1, p3, st1 = self._send_turn(eng, prompt1, conv_id="", resp_conv_id="c_sb_1", split_chunks=True)
        self.assertTrue(p1.startswith(f"@host [Project: my-app | dir: {app_dir}"))
        self.assertTrue(p1.endswith(f"] {prompt1}"))
        self.assertEqual(p3, p1)
        self.assertEqual(st1.project_slug, "my-app")

        # Verify conv_projects gained title column idempotently, promoted c_sb_1, and populated conv_catalog
        conn = sqlite3.connect(str(db_path))
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_projects)").fetchall()}
        self.assertIn("title", cols)
        cp_row = conn.execute(
            "SELECT project_slug, title FROM conv_projects WHERE conv_id = ?", ("c_sb_1",)
        ).fetchone()
        cc_row = conn.execute(
            "SELECT title, is_agent_chat FROM conv_catalog WHERE conv_id = ?", ("c_sb_1",)
        ).fetchone()
        ws_row = conn.execute(
            "SELECT value FROM workspace_state WHERE key = ?", (SIDEBAR_SELECTED_PROJECT_KEY,)
        ).fetchone()
        conn.close()

        self.assertEqual(cp_row, ("my-app", expected_snippet))
        self.assertEqual(cc_row, (expected_snippet, 1))
        # sidebar_selected_project MUST remain intact after promotion!
        self.assertEqual(ws_row, ("my-app",))

        # Telemetry & state snapshot must NEVER contain prompt text or fallback title
        log_text = (self.td / "bridge.jsonl").read_text(encoding="utf-8")
        state_text = (self.td / "state.json").read_text(encoding="utf-8")
        self.assertNotIn("SECRET_SIDEBAR_PROMPT", log_text)
        self.assertNotIn("SECRET_SIDEBAR_PROMPT", state_text)

        # Second brand-new chat ALSO inherits locked sidebar_selected_project!
        p1_2, p3_2, st2 = self._send_turn(eng, "second new chat", conv_id="", resp_conv_id="c_sb_2")
        self.assertTrue(p1_2.startswith(f"@host [Project: my-app | dir: {app_dir}"))
        self.assertEqual(p3_2, p1_2)
        self.assertEqual(st2.project_slug, "my-app")
        self.assertEqual(eng._lookup_conv_project("c_sb_2"), "my-app")

        # Explicit __pending_new_chat__ takes precedence over sidebar_selected_project, gets deleted,
        # and still leaves sidebar_selected_project intact for the next chat!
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
        self.assertEqual(eng._lookup_conv_project(""), "my-app")

        # Existing conv_catalog title is NOT overwritten by Turn-1 fallback snippet
        eng.upsert_conv_catalog([{"conv_id": "c_sb_pre", "title": "Server Generated Title", "is_agent_chat": True}])
        self._send_turn(eng, "raw prompt text should not overwrite", conv_id="", resp_conv_id="c_sb_pre")
        conn = sqlite3.connect(str(db_path))
        pre_cat = conn.execute("SELECT title FROM conv_catalog WHERE conv_id = ?", ("c_sb_pre",)).fetchone()
        pre_cp = conn.execute("SELECT title FROM conv_projects WHERE conv_id = ?", ("c_sb_pre",)).fetchone()
        conn.close()
        self.assertEqual(pre_cat, ("Server Generated Title",))
        self.assertEqual(pre_cp, ("Server Generated Title",))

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


if __name__ == "__main__":
    unittest.main()
