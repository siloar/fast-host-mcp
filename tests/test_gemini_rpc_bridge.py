"""Unit tests for gateway/gemini_rpc_bridge.py."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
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
    LOG_KEEP_LINES,
    LOG_MAX_BYTES,
    PATH_REQ1_CONV_ID,
    PATH_REQ1_PROMPT,
    PATH_REQ3_PROMPT,
    ProcessQueryRequestFramer,
    ProcessQueryResponseObserver,
    decode_grpc_payload,
    decode_varint,
    encode_grpc_frame,
    encode_ld_field,
    encode_varint,
    encode_varint_field,
    get_str_at_path,
    get_varint_at_path,
    parse_wire_fields,
    reattach_mihomo_bridge,
    rewrite_bytes_at_path,
    select_stale_mihomo_connection_ids,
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

    def _make_engine(self, mode: str = "smart", reanchor_turns: int = 0, mention: str = "@host ") -> BridgeEngine:
        cfg = BridgeConfig(
            mode=mode,
            mention=mention,
            reanchor_turns=reanchor_turns,
            log_path=self.td / "bridge.jsonl",
            state_path=self.td / "state.json",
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


if __name__ == "__main__":
    unittest.main()
