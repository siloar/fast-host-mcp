"""Unit tests for gateway/win_grpc_bridge.py."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, quote, unquote

import gateway.win_grpc_bridge as wgb
from gateway.win_grpc_bridge import (
    DEFAULT_INJECT_CAPS,
    GRPC_TARGET_HOST,
    MITM_HOSTS,
    PATH_WC_SESSION_PROMPT,
    PATH_WC_USER_PROMPT,
    WEB_TARGET_HOST,
    Http1WebChannelSession,
    WinBridgeConfig,
    WinBridgeState,
    _decode_cmd_output,
    build_tool_result_request,
    decide_web_prompt_action,
    decode_fields,
    decode_pb_struct,
    encode_beyond_struct,
    encode_function_declaration,
    encode_ld_field,
    encode_varint_field,
    format_list_mcp_result,
    install_ca_windows,
    pack_grpc_frame,
    pack_varints,
    parse_execute_remote_tools_response,
    pb_get_bytes,
    pb_get_str,
    rewrite_register_device,
    rewrite_webchannel_form_body,
    split_execute_remote_tools_frame,
    unpack_grpc_frames,
    unpack_varints,
    update_http_content_length,
)


def _build_register_device(caps: list[int], existing_tools: list[str] | None = None) -> bytes:
    ddi = bytearray()
    ddi.extend(encode_ld_field(1, b"test-win-host"))
    for name in (existing_tools or []):
        ddi.extend(encode_ld_field(2, encode_ld_field(1, name.encode("utf-8")) + encode_ld_field(2, b"existing")))
    ddi.extend(encode_ld_field(6, b"device-uuid-0001"))
    ddi.extend(encode_ld_field(7, pack_varints(caps)))
    ddi.extend(encode_varint_field(12, 2))  # WINDOWS
    ddi.extend(encode_ld_field(99, b"\xca\xfe\xba\xbe"))  # unknown field preserved verbatim
    return encode_ld_field(4, encode_ld_field(1, b"1.8.0")) + encode_ld_field(5, bytes(ddi))


def _build_exec_response(calls: list[tuple[str, str, dict]], conv_id: str = "c_test123") -> bytes:
    f2 = bytearray()
    for name, cid, args in calls:
        fc = (
            encode_ld_field(1, name.encode("utf-8"))
            + encode_ld_field(2, cid.encode("utf-8"))
            + encode_ld_field(3, encode_beyond_struct(args))
        )
        f2.extend(encode_ld_field(1, fc))
    return (
        encode_ld_field(2, bytes(f2))
        + encode_ld_field(5, conv_id.encode("utf-8"))
        + encode_varint_field(6, 1)
    )


def _build_wc_session_start(
    *,
    is_task: bool,
    conv_id: str = "",
    turn_flag: int = 0,
    commit_tag: str = "",
    inline_prompt: str = "",
) -> bytes:
    inner = bytearray()
    inner.extend(encode_ld_field(1, encode_ld_field(1, inline_prompt.encode("utf-8"))))
    inner.extend(encode_ld_field(18, encode_ld_field(1, encode_varint_field(1, turn_flag))))
    inner.extend(encode_varint_field(50, 41 if is_task else 0))
    f72 = bytearray()
    if conv_id:
        f72.extend(encode_ld_field(1, conv_id.encode("utf-8")))
    if commit_tag:
        f72.extend(encode_ld_field(8, commit_tag.encode("utf-8")))
    if f72:
        inner.extend(encode_ld_field(72, bytes(f72)))
    if is_task and not conv_id and turn_flag == 0:
        inner.extend(encode_varint_field(84, 1))
    if is_task:
        inner.extend(encode_ld_field(87, encode_ld_field(1, b"desktop-device")))
    inner.extend(encode_ld_field(99, b"\xde\xad\xbe\xef"))  # unknown field preserved verbatim
    return encode_ld_field(1, encode_ld_field(8, encode_ld_field(5, encode_ld_field(1, bytes(inner)))))


def _build_wc_user_message(prompt: str) -> bytes:
    f2 = (
        encode_varint_field(1, 1)
        + encode_ld_field(9, encode_ld_field(1, prompt.encode("utf-8")))
        + encode_ld_field(98, b"\x01\x02\x03\x04")  # unknown field preserved verbatim
    )
    return encode_ld_field(2, f2)


def _encode_wc_form(messages: list[bytes], ofs: int = 0) -> bytes:
    parts = [f"count={len(messages)}", f"ofs={ofs}"]
    for i, msg in enumerate(messages):
        enc = quote(base64.b64encode(msg).decode("ascii"), safe="")
        parts.append(f"req{i}___data__={enc}")
    return "&".join(parts).encode("ascii")


def _decode_wc_form_req(body: bytes, index: int = 0) -> bytes:
    qs = parse_qs(body.decode("ascii"), keep_blank_values=True)
    raw = qs[f"req{index}___data__"][0]
    return base64.b64decode(unquote(raw).replace(" ", "+"))


class TestWinGrpcBridgeCodec(unittest.TestCase):
    def test_struct_roundtrip(self) -> None:
        obj = {
            "action": "hw",
            "count": 3,
            "ratio": 1.5,
            "flag": True,
            "none_val": None,
            "nested": {"k": "中文", "arr": [1, "two", False]},
        }
        raw = encode_beyond_struct(obj)
        self.assertEqual(decode_pb_struct(raw), obj)

    def test_grpc_frame_pack_unpack_compressed_and_raw(self) -> None:
        p1 = b"hello-raw-payload"
        p2 = b"hello-gzip-payload" * 20
        buf = bytearray(pack_grpc_frame(p1, comp=0) + pack_grpc_frame(p2, comp=1))
        frames = unpack_grpc_frames(buf)
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0], (0, p1))
        self.assertEqual(frames[1], (1, p2))
        self.assertEqual(len(buf), 0)

    def test_encode_function_declaration_annotations_and_schema(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["hw", "ports"], "description": "Inspection mode"},
                "limit": {"anyOf": [{"type": "integer"}, {"type": "null"}], "description": "Max items"},
            },
            "required": ["action"],
        }
        fd = encode_function_declaration("custom_local_mcp__win-host:sys_info", "[win-host] Inspect", schema)
        fields = {fn: v for fn, _wt, v, _raw in decode_fields(fd)}
        self.assertEqual(fields[1], b"custom_local_mcp__win-host:sys_info")
        self.assertEqual(fields[2], b"[win-host] Inspect")
        self.assertIn(3, fields)
        # ToolAnnotations f5: read_only_hint(f2)=1, destructive_hint(f3)=0
        ann = {fn: v for fn, _wt, v, _raw in decode_fields(fields[5])}
        self.assertEqual(ann.get(2), 1)
        self.assertEqual(ann.get(3), 0)
        self.assertNotIn(7, fields)  # defer_loading=False

    def test_rewrite_register_device_injects_tools_caps_and_preserves_unknown(self) -> None:
        raw_req = _build_register_device([379, 451, 506])
        tools = [
            {"name": "sys_info", "description": "Hardware info", "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}}}},
            {"name": "sh", "description": "Run shell", "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}}}},
        ]
        rewritten, info = rewrite_register_device(raw_req, tools, server_name="win-host")
        self.assertTrue(info["found_ddi"])
        self.assertEqual(info["injected_tools"], 2)
        self.assertEqual(info["added_caps"], [558])

        # Verify decoded DDI contents
        top = decode_fields(rewritten)
        ddi_bytes = next(v for fn, wt, v, _ in top if fn == 5 and wt == 2)
        ddi_fields = decode_fields(ddi_bytes)
        caps = []
        tool_names = []
        unknown_99 = None
        for fn, wt, v, _ in ddi_fields:
            if fn == 7 and wt == 2:
                caps.extend(unpack_varints(v))
            elif fn == 2 and wt == 2:
                tname = next(tv for tfn, twt, tv, _ in decode_fields(v) if tfn == 1 and twt == 2)
                tool_names.append(tname.decode("utf-8"))
            elif fn == 99 and wt == 2:
                unknown_99 = v
        self.assertEqual(caps, [379, 451, 506, 558])
        self.assertEqual(tool_names, ["custom_local_mcp__win-host:sys_info", "custom_local_mcp__win-host:sh"])
        self.assertEqual(unknown_99, b"\xca\xfe\xba\xbe")

        # Idempotent if applied a second time
        rewritten2, info2 = rewrite_register_device(rewritten, tools, server_name="win-host")
        self.assertEqual(info2["injected_tools"], 0)
        self.assertEqual(info2["added_caps"], [])
        self.assertEqual(len(rewritten2), len(rewritten))

    def test_split_execute_remote_tools_pure_virtual_pure_native_and_mixed(self) -> None:
        is_virtual = lambda c: c["name"].startswith("custom_local_mcp__win-host:")

        # 1. Pure virtual batch -> fully intercepted, nothing forwarded
        pure_v = _build_exec_response([
            ("custom_local_mcp__win-host:sys_info", "c1", {"action": "hw"}),
            ("custom_local_mcp__win-host:sys_info", "c2", {"action": "ports"}),
        ])
        inter, pass_b = split_execute_remote_tools_frame(pure_v, is_virtual)
        self.assertEqual([c["id"] for c in inter], ["c1", "c2"])
        self.assertIsNone(pass_b)

        # 2. Pure native batch -> untouched byte-for-byte
        pure_n = _build_exec_response([("run_command", "n1", {"CommandLine": "dir"})])
        inter_n, pass_n = split_execute_remote_tools_frame(pure_n, is_virtual)
        self.assertEqual(inter_n, [])
        self.assertEqual(pass_n, pure_n)

        # 3. Mixed batch -> virtual calls intercepted, native call + metadata preserved!
        mixed = _build_exec_response([
            ("custom_local_mcp__win-host:sys_info", "v1", {"action": "hw"}),
            ("run_command", "n2", {"CommandLine": "echo hi"}),
        ], conv_id="c_mixed")
        inter_m, pass_m = split_execute_remote_tools_frame(mixed, is_virtual)
        self.assertEqual(len(inter_m), 1)
        self.assertEqual(inter_m[0]["name"], "custom_local_mcp__win-host:sys_info")
        self.assertIsNotNone(pass_m)
        rem_calls, meta = parse_execute_remote_tools_response(pass_m or b"")
        self.assertEqual(len(rem_calls), 1)
        self.assertEqual(rem_calls[0]["name"], "run_command")
        self.assertEqual(rem_calls[0]["id"], "n2")
        self.assertEqual(meta.get("conversation_id"), "c_mixed")
        self.assertTrue(meta.get("is_local_execution"))

    def test_build_tool_result_request_and_list_mcp_format(self) -> None:
        req = build_tool_result_request([
            ("custom_local_mcp__win-host:sys_info", "call_99", {"ok": True, "gpu": "RTX 5090 D"}),
        ])
        top = decode_fields(req)
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0][0], 2)
        f2_fields = decode_fields(top[0][2])
        fr = {fn: v for fn, _wt, v, _ in decode_fields(f2_fields[0][2])}
        self.assertEqual(fr[1], b"custom_local_mcp__win-host:sys_info")
        self.assertEqual(fr[2], b"call_99")
        self.assertEqual(decode_pb_struct(fr[3]), {"ok": True, "gpu": "RTX 5090 D"})

        listed = format_list_mcp_result([{"name": "sys_info", "description": "Inspect"}], "win-host", 8788)
        parsed = json.loads(listed["tools"])
        self.assertEqual(parsed["servers"][0]["serverName"], "win-host")
        self.assertEqual(parsed["servers"][0]["tools"][0]["toolAnnotations"]["destructiveHint"], False)


class TestWinWebChannelBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        rt_dir = self.tmp_dir / "runtime"
        rt_dir.mkdir(parents=True, exist_ok=True)
        env_p = mock.patch.dict(
            os.environ,
            {
                "FAST_HOST_RUNTIME_DIR": str(rt_dir),
                "FAST_HOST_MEMORY_DB": str(self.tmp_dir / "memory_index.db"),
                "FAST_HOST_AUDIT_LOG": str(rt_dir / "fast-host-mcp-audit.jsonl"),
                "FAST_HOST_BRIDGE_STATE_PATH": str(self.tmp_dir / "win-bridge-state.json"),
            },
            clear=False,
        )
        env_p.start()
        self.addCleanup(env_p.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_state(self, *, mode: str = "inject", prompt_mode: str = "smart") -> WinBridgeState:
        cfg = WinBridgeConfig(
            server_name="win-host",
            mode=mode,
            prompt_mode=prompt_mode,
            data_dir=self.tmp_dir,
        )
        return WinBridgeState(cfg)

    def test_mitm_hosts_strictly_scoped(self) -> None:
        self.assertEqual(MITM_HOSTS, frozenset({GRPC_TARGET_HOST, WEB_TARGET_HOST}))
        self.assertNotIn("gemini.google.com", MITM_HOSTS)
        self.assertNotIn("accounts.google.com", MITM_HOSTS)

    def test_chat_mode_turn1_never_injected_and_zero_pii_logged(self) -> None:
        state = self._make_state()
        secret_prompt = "SECRET_CHAT_PROMPT_XYZ_123"
        path = "/v1/processSession?VER=8&gsessionid=GS_SECRET_1&SID=SID_SECRET_1&RID=1"

        body0 = _encode_wc_form([_build_wc_session_start(is_task=False)], ofs=0)
        out0, ch0 = rewrite_webchannel_form_body(path, body0, state)
        self.assertFalse(ch0)
        self.assertEqual(out0, body0)

        body1 = _encode_wc_form([_build_wc_user_message(secret_prompt)], ofs=1)
        out1, ch1 = rewrite_webchannel_form_body(path, body1, state)
        self.assertFalse(ch1)
        self.assertEqual(out1, body1)
        self.assertEqual(state.counters["web_prompts_skipped_chat"], 1)
        self.assertEqual(state.counters["web_prompts_injected"], 0)

        log_text = state.cfg.log_path.read_text(encoding="utf-8")
        self.assertIn('"reason": "chat_mode"', log_text)
        self.assertNotIn(secret_prompt, log_text)
        self.assertNotIn("SID_SECRET_1", log_text)
        self.assertNotIn("GS_SECRET_1", log_text)

    def test_task_turn1_split_posts_and_batched_count2_injects_and_preserves_unknown(self) -> None:
        state = self._make_state()
        path = "/v1/processSession?VER=8&gsessionid=GS_T1&SID=SID_T1&RID=10"
        prompt = "帮我看下当前监听端口和显卡型号"

        # Split posts: ofs=0 (f1) then ofs=1 (f2)
        body0 = _encode_wc_form([_build_wc_session_start(is_task=True)], ofs=0)
        out0, ch0 = rewrite_webchannel_form_body(path, body0, state)
        self.assertFalse(ch0)
        self.assertEqual(out0, body0)

        body1 = _encode_wc_form([_build_wc_user_message(prompt)], ofs=1)
        out1, ch1 = rewrite_webchannel_form_body(path, body1, state)
        self.assertTrue(ch1)
        pb1 = _decode_wc_form_req(out1, 0)
        self.assertEqual(pb_get_str(pb1, PATH_WC_USER_PROMPT), f"@win-host {prompt}")
        self.assertEqual(pb_get_bytes(pb1, (2, 98)), b"\x01\x02\x03\x04")
        self.assertEqual(state.counters["web_prompts_injected"], 1)

        # Batched count=2 (f1 + f2 in one POST)
        path2 = "/v1/processSession?VER=8&gsessionid=GS_T1B&SID=SID_T1B&RID=11"
        body_batch = _encode_wc_form(
            [_build_wc_session_start(is_task=True), _build_wc_user_message("检查内存")],
            ofs=0,
        )
        out_batch, ch_batch = rewrite_webchannel_form_body(path2, body_batch, state)
        self.assertTrue(ch_batch)
        pb_f2 = _decode_wc_form_req(out_batch, 1)
        self.assertEqual(pb_get_str(pb_f2, PATH_WC_USER_PROMPT), "@win-host 检查内存")
        # Ensure original prompt never appears in logs
        log_text = state.cfg.log_path.read_text(encoding="utf-8")
        self.assertNotIn(prompt, log_text)
        self.assertNotIn("检查内存", log_text)
        self.assertNotIn("SID_T1", log_text)

    def test_task_turn2_smart_skip_and_always_mode_and_observe_mode(self) -> None:
        # 1. smart mode skips Turn 2
        state_smart = self._make_state(mode="inject", prompt_mode="smart")
        path = "/v1/processSession?VER=8&gsessionid=GS_T2&SID=SID_T2"
        body_t2 = _encode_wc_form(
            [
                _build_wc_session_start(is_task=True, conv_id="c_0123456789abcdef", turn_flag=1),
                _build_wc_user_message("顺便看下内存前3进程"),
            ],
            ofs=0,
        )
        out_s, ch_s = rewrite_webchannel_form_body(path, body_t2, state_smart)
        self.assertFalse(ch_s)
        self.assertEqual(out_s, body_t2)
        self.assertEqual(state_smart.counters["web_prompts_skipped_turn2"], 1)

        # 2. always mode injects on Turn 2
        state_always = self._make_state(mode="inject", prompt_mode="always")
        out_a, ch_a = rewrite_webchannel_form_body(path, body_t2, state_always)
        self.assertTrue(ch_a)
        self.assertEqual(pb_get_str(_decode_wc_form_req(out_a, 1), PATH_WC_USER_PROMPT), "@win-host 顺便看下内存前3进程")

        # 3. observe mode NEVER mutates even Task Turn 1
        state_obs = self._make_state(mode="observe", prompt_mode="smart")
        body_t1 = _encode_wc_form(
            [_build_wc_session_start(is_task=True), _build_wc_user_message("查端口")],
            ofs=0,
        )
        out_o, ch_o = rewrite_webchannel_form_body(path, body_t1, state_obs)
        self.assertFalse(ch_o)
        self.assertEqual(out_o, body_t1)

        # 4. response_committed background session is always skipped
        body_commit = _encode_wc_form(
            [
                _build_wc_session_start(is_task=True, conv_id="", turn_flag=0, commit_tag="response_committed"),
                _build_wc_user_message("commit ping"),
            ],
            ofs=0,
        )
        out_c, ch_c = rewrite_webchannel_form_body(path, body_commit, state_always)
        self.assertFalse(ch_c)
        self.assertEqual(out_c, body_commit)

    def test_raw_strip_manual_mention_skip_and_fenced_decorator_not_skipped(self) -> None:
        # !raw strips prefix cleanly
        state = self._make_state()
        path = "/v1/processSession?VER=8&SID=SID_RAW"
        body_raw = _encode_wc_form(
            [_build_wc_session_start(is_task=True), _build_wc_user_message("!raw 只用纯文本回答")],
            ofs=0,
        )
        out_raw, ch_raw = rewrite_webchannel_form_body(path, body_raw, state)
        self.assertTrue(ch_raw)
        self.assertEqual(pb_get_str(_decode_wc_form_req(out_raw, 1), PATH_WC_USER_PROMPT), "只用纯文本回答")
        self.assertEqual(state.counters["web_prompts_stripped_raw"], 1)

        # Manual @win-host or @other mention skips injection
        self.assertEqual(
            decide_web_prompt_action("@win-host 查端口", is_task=True, is_turn1=True, mention="@win-host "),
            ("pass", "manual_host_mention"),
        )
        self.assertEqual(
            decide_web_prompt_action("请用 @other-agent 分析", is_task=True, is_turn1=True, mention="@win-host "),
            ("pass", "has_at_mention"),
        )
        self.assertEqual(
            decide_web_prompt_action("   ", is_task=True, is_turn1=True, mention="@win-host "),
            ("pass", "empty_prompt"),
        )

        # Fenced code @decorator, email, and multiline @dataclass must NOT be falsely skipped
        fenced = "```python\n@decorator\ndef foo():\n    pass\n```\n帮我重构这段代码"
        self.assertEqual(
            decide_web_prompt_action(fenced, is_task=True, is_turn1=True, mention="@win-host "),
            ("inject", "turn1"),
        )
        self.assertEqual(
            decide_web_prompt_action("联系 test@example.com 查日志", is_task=True, is_turn1=True, mention="@win-host "),
            ("inject", "turn1"),
        )
        self.assertEqual(
            decide_web_prompt_action("@dataclass\nclass Item: pass\n解释", is_task=True, is_turn1=True, mention="@win-host "),
            ("inject", "turn1"),
        )

        # Inline prompt inside f1.f8.f5.f1.f1.f1 is also rewritten when non-empty
        body_f1_inline = _encode_wc_form(
            [_build_wc_session_start(is_task=True, inline_prompt="快速任务")],
            ofs=0,
        )
        out_f1, ch_f1 = rewrite_webchannel_form_body("/v1/processSession?SID=SID_F1", body_f1_inline, state)
        self.assertTrue(ch_f1)
        pb_f1 = _decode_wc_form_req(out_f1, 0)
        self.assertEqual(pb_get_str(pb_f1, PATH_WC_SESSION_PROMPT), "@win-host 快速任务")
        self.assertEqual(pb_get_bytes(pb_f1, (1, 8, 5, 1, 99)), b"\xde\xad\xbe\xef")

    def test_malformed_payload_fail_safe_passthrough_and_content_length_update(self) -> None:
        state = self._make_state()
        for bad_body in (
            b"count=1&ofs=0&req0___data__=!!!NOT_VALID_BASE64!!!",
            b"count=1&ofs=0&req0___data__=" + quote(base64.b64encode(b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff"), safe="").encode("ascii"),
            b"\xff\xfe\x00non-ascii",
        ):
            out, ch = rewrite_webchannel_form_body("/v1/processSession?SID=S_BAD", bad_body, state)
            self.assertFalse(ch)
            self.assertEqual(out, bad_body)

        head = (
            b"POST /v1/processSession?VER=8&SID=abc HTTP/1.1\r\n"
            b"Host: geminiweb-pa.clients6.google.com\r\n"
            b"Cookie: SID=secret_cookie_val\r\n"
            b"content-length: 180\r\n"
            b"Content-Type: application/x-www-form-urlencoded\r\n\r\n"
        )
        updated = update_http_content_length(head, 202)
        self.assertIn(b"content-length: 202\r\n", updated)
        self.assertIn(b"Cookie: SID=secret_cookie_val\r\n", updated)
        self.assertTrue(updated.startswith(b"POST /v1/processSession?VER=8&SID=abc HTTP/1.1\r\n"))
        self.assertTrue(updated.endswith(b"\r\n\r\n"))

    def test_http1_webchannel_session_end_to_end_keepalive_and_streaming(self) -> None:
        state = self._make_state()
        received_requests: list[tuple[bytes, bytes]] = []

        async def _run_scenario() -> bytes:
            async def fake_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                try:
                    for _ in range(3):
                        hdr = await reader.readuntil(b"\r\n\r\n")
                        cl = 0
                        for ln in hdr[:-4].split(b"\r\n")[1:]:
                            if ln.lower().startswith(b"content-length:"):
                                cl = int(ln.split(b":", 1)[1].strip())
                        body = await reader.readexactly(cl) if cl else b""
                        received_requests.append((hdr, body))
                        if hdr.startswith(b"GET "):
                            writer.write(
                                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                                b"5\r\nchunk\r\n0\r\n\r\n"
                            )
                        else:
                            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                        await writer.drain()
                finally:
                    writer.close()

            upstream_srv = await asyncio.start_server(fake_upstream, "127.0.0.1", 0)
            up_port = upstream_srv.sockets[0].getsockname()[1]

            async def bridge_handler(cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
                sr, sw = await asyncio.open_connection("127.0.0.1", up_port)
                sess = Http1WebChannelSession(cr, cw, sr, sw, state)
                await sess.run()

            bridge_srv = await asyncio.start_server(bridge_handler, "127.0.0.1", 0)
            br_port = bridge_srv.sockets[0].getsockname()[1]

            try:
                cr, cw = await asyncio.open_connection("127.0.0.1", br_port)
                b0 = _encode_wc_form([_build_wc_session_start(is_task=True)], ofs=0)
                b1 = _encode_wc_form([_build_wc_user_message("查端口")], ofs=1)
                req_get = b"GET /v1/processSession?VER=8&SID=S_LIVE&TYPE=xmlhttp HTTP/1.1\r\nHost: geminiweb-pa.clients6.google.com\r\n\r\n"
                req_p0 = (
                    b"POST /v1/processSession?VER=8&SID=S_LIVE HTTP/1.1\r\n"
                    b"Host: geminiweb-pa.clients6.google.com\r\n"
                    b"Authorization: Bearer test-token\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(b0)}\r\n\r\n".encode("ascii")
                    + b0
                )
                req_p1 = (
                    b"POST /v1/processSession?VER=8&SID=S_LIVE HTTP/1.1\r\n"
                    b"Host: geminiweb-pa.clients6.google.com\r\n"
                    b"Authorization: Bearer test-token\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(b1)}\r\n\r\n".encode("ascii")
                    + b1
                )
                cw.write(req_get + req_p0 + req_p1)
                await cw.drain()
                cw.write_eof()
                resp = await asyncio.wait_for(cr.read(), timeout=5)
                cw.close()
                return resp
            finally:
                bridge_srv.close()
                upstream_srv.close()
                await bridge_srv.wait_closed()
                await upstream_srv.wait_closed()

        all_resp = asyncio.run(_run_scenario())
        self.assertIn(b"5\r\nchunk\r\n0\r\n\r\n", all_resp)
        self.assertEqual(len(received_requests), 3)
        # GET passed untouched
        self.assertTrue(received_requests[0][0].startswith(b"GET /v1/processSession?VER=8&SID=S_LIVE&TYPE=xmlhttp "))
        # POST ofs=1 rewritten with accurate Content-Length and Authorization preserved
        p1_hdr, p1_body = received_requests[2]
        self.assertIn(b"Authorization: Bearer test-token\r\n", p1_hdr)
        self.assertIn(f"Content-Length: {len(p1_body)}\r\n".encode("ascii"), p1_hdr)
        self.assertEqual(pb_get_str(_decode_wc_form_req(p1_body, 0), PATH_WC_USER_PROMPT), "@win-host 查端口")

    def test_ca_windows_gbk_decode_and_local_machine_first_with_fallback(self) -> None:
        gbk_bytes = "已将证书添加到存储中".encode("gbk")
        self.assertEqual(_decode_cmd_output(gbk_bytes), "已将证书添加到存储中")
        self.assertIsInstance(_decode_cmd_output(b"\x80\xff\xfe"), str)

        ca_path = self.tmp_dir / "ca.pem"
        ca_path.write_bytes(b"FAKE_PEM")

        class _FakeCert:
            def public_bytes(self, _enc: object) -> bytes:
                return b"FAKE_DER"

        fake_x509 = mock.MagicMock()
        fake_x509.load_pem_x509_certificate.return_value = _FakeCert()
        fake_ser = mock.MagicMock()
        fake_ser.Encoding.DER = "DER"

        # Case 1: Admin install into LocalMachine\Root succeeds with GBK stdout
        with (
            mock.patch.object(wgb.os, "name", "nt"),
            mock.patch.object(wgb, "x509", fake_x509),
            mock.patch.object(wgb, "serialization", fake_ser, create=True),
            mock.patch.object(wgb, "cert_thumbprint_sha1", return_value="AABBCC"),
            mock.patch.object(wgb, "_windows_cert_in_store", return_value=False),
            mock.patch.object(
                wgb.subprocess,
                "run",
                return_value=mock.Mock(returncode=0, stdout=gbk_bytes, stderr=b""),
            ) as m_run,
        ):
            res = install_ca_windows(ca_path)
            self.assertTrue(res["ok"])
            self.assertEqual(res["store"], "LocalMachine\\Root")
            self.assertIn("已将证书", res["output"])
            self.assertNotIn("-user", m_run.call_args[0][0])

        # Case 2: Non-admin LocalMachine\Root fails -> falls back to CurrentUser\Root
        gbk_denied = "拒绝访问".encode("gbk")
        with (
            mock.patch.object(wgb.os, "name", "nt"),
            mock.patch.object(wgb, "x509", fake_x509),
            mock.patch.object(wgb, "serialization", fake_ser, create=True),
            mock.patch.object(wgb, "cert_thumbprint_sha1", return_value="AABBCC"),
            mock.patch.object(wgb, "_windows_cert_in_store", return_value=False),
            mock.patch.object(
                wgb.subprocess,
                "run",
                side_effect=[
                    mock.Mock(returncode=5, stdout=b"", stderr=gbk_denied),
                    mock.Mock(returncode=0, stdout=gbk_bytes, stderr=b""),
                ],
            ) as m_run,
        ):
            res2 = install_ca_windows(ca_path)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["store"], "CurrentUser\\Root")
            self.assertIn("拒绝访问", res2["local_machine_error"])
            self.assertIn("-user", m_run.call_args_list[1][0][0])

        # Case 3: ensure_certs multi-SAN verification (when cryptography is installed)
        if wgb.x509 is not None:
            ca_c, leaf_c, _leaf_k = wgb.ensure_certs(self.tmp_dir / "certs")
            self.assertTrue(ca_c.is_file())
            leaf = wgb.x509.load_pem_x509_certificate(leaf_c.read_bytes())
            sans = set(
                leaf.extensions.get_extension_for_class(wgb.x509.SubjectAlternativeName)
                .value.get_values_for_type(wgb.x509.DNSName)
            )
            self.assertEqual(sans, set(MITM_HOSTS))

    def test_wave_b4_in_flight_busy_conv_error_cleanup_and_title_dedup_backoff(self) -> None:
        import sqlite3
        import time

        db_path = self.tmp_dir / "win_mem.db"
        sqlite3.connect(str(db_path)).close()
        state_path = self.tmp_dir / "win_state.json"
        cfg = WinBridgeConfig(
            server_name="win-host",
            mode="inject",
            prompt_mode="smart",
            data_dir=self.tmp_dir,
            state_path=state_path,
            memory_db_path=db_path,
        )
        state = WinBridgeState(cfg)

        # 1. in_flight_flows / busy_conv_ids tracking + atomic snapshot (zero PII)
        f2 = state.next_flow_id()
        f1 = state.next_flow_id()
        state.mark_flow_in_flight(f2, conv_id="c_win_stale_2")
        state.in_flight_flows[f2]["started_ts"] = time.time() - (wgb.IN_FLIGHT_STALE_TTL_SEC + 30.0)
        state.mark_flow_in_flight(f1, conv_id="c_win_active_1")
        state.write_snapshot()
        snap1 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap1["busy_conv_ids"], ["c_win_active_1"])
        self.assertEqual(snap1["last_active_conv_id"], "c_win_active_1")
        self.assertEqual(snap1["in_flight_count"], 1)

        # 2. error(flow) clears in-flight flow & classifies ~270s CANCEL as pq_client_cancel_timeout
        state.in_flight_flows[f1]["started_ts"] = time.time() - 270.0
        cleared = state.error({"flow_id": f1, "conv_id": "c_win_active_1", "reason": "pq", "error": "stream reset by client (CANCEL)"})
        self.assertTrue(cleared)
        self.assertEqual(state.get_busy_conv_ids(), [])
        snap2 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(snap2["busy_conv_ids"], [])
        log_lines = [json.loads(ln) for ln in state.cfg.log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(any(e.get("event") == "pq_client_cancel_timeout" for e in log_lines))

        # 3. Title dedup (10 repeats -> 1 write) + ephemeral guard + 10s failure backoff + zero title PII in logs/state
        secret_title = "Windows Private Stream Title 9981"
        with mock.patch.object(state, "upsert_conv_catalog", wraps=state.upsert_conv_catalog) as spy_up:
            for _ in range(10):
                state.observe_title_update("c_win_title_1", secret_title, flow_id=9)
            self.assertEqual(spy_up.call_count, 1)
        self.assertEqual(state.counters["conv_title_updates"], 1)

        # Ephemeral title preserved against catalog overwrite
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted) "
                "VALUES ('c_win_eph_1', 'Win Ephemeral', 1, ?, 'ephemeral', 1)",
                (time.time(),),
            )
            conn.commit()
        state.upsert_conv_catalog(
            [{"conv_id": "c_win_eph_1", "title": "Attempted Overwrite", "is_agent_chat": True, "updated_epoch": time.time() + 5}],
            title_source="catalog",
        )
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute("SELECT title, title_source, is_deleted FROM conv_catalog WHERE conv_id = 'c_win_eph_1'").fetchone()
        self.assertEqual(tuple(row), ("Win Ephemeral", "ephemeral", 1))

        # Negative-cache backoff on transient DB failure (returns 0 -> skips retries within cooldown)
        with mock.patch.object(state, "upsert_conv_catalog", return_value=0) as spy_fail:
            for _ in range(5):
                state.observe_title_update("c_win_fail_1", "Transient Title", flow_id=10)
            self.assertEqual(spy_fail.call_count, 1)

        # Strict privacy: secret title must NEVER leak into JSONL logs or state snapshot
        state.write_snapshot()
        self.assertNotIn(secret_title, state.cfg.log_path.read_text(encoding="utf-8"))
        self.assertNotIn(secret_title, state_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
