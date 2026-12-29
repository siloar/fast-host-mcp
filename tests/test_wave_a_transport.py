"""Wave A unit tests for tool_registry, server slimming/identity, routing/proxy pool+bulkheads, batch parallel+images, and filesystem ETag/truncation."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from mcp.types import ImageContent, TextContent
from starlette.datastructures import Headers


_REPO_MODULE_PREFIXES = ("core.", "tools.", "gateway.")
_REPO_MODULE_EXACT = {
    "server",
    "cloud_gateway",
    "core",
    "tools",
    "gateway",
    "ops_verify_and_pack",
    "sync_gemini_local_mcp",
}


def _is_repo_module(name: str) -> bool:
    return name in _REPO_MODULE_EXACT or name.startswith(_REPO_MODULE_PREFIXES)


def _evict_repo_modules(keep: set[str]) -> None:
    proxy_loaded = sys.modules.get("gateway.proxy")
    if proxy_loaded is not None:
        reset_fn = getattr(proxy_loaded, "_reset_conn_pool", None)
        if callable(reset_fn):
            try:
                reset_fn()
            except Exception:
                pass
        pool = getattr(proxy_loaded, "_PROXY_POOL", None)
        if pool is not None:
            try:
                pool.shutdown(wait=False)
            except Exception:
                pass
    for mod_name in list(sys.modules):
        if _is_repo_module(mod_name) and mod_name not in keep:
            sys.modules.pop(mod_name, None)
            if "." in mod_name:
                parent_name, attr = mod_name.rsplit(".", 1)
                parent = sys.modules.get(parent_name)
                if parent is not None and hasattr(parent, attr):
                    try:
                        delattr(parent, attr)
                    except Exception:
                        pass
    for pkg_name in ("core", "tools", "gateway"):
        pkg = sys.modules.get(pkg_name)
        if pkg is None:
            continue
        for attr in list(vars(pkg)):
            full = f"{pkg_name}.{attr}"
            if full not in sys.modules and isinstance(getattr(pkg, attr, None), type(sys)):
                try:
                    delattr(pkg, attr)
                except Exception:
                    pass


def setUpModule():
    global server, runtime, execution, workspace, registry, routing, proxy, batch_mod, media_mod, ops_pack, home
    pre_loaded = set(sys.modules)
    keep_on_teardown = {m for m in pre_loaded if _is_repo_module(m) and m in {"core", "core.memory"}}
    _evict_repo_modules(keep_on_teardown)

    folder = tempfile.TemporaryDirectory(prefix="fhm_wave_a_transport_")
    unittest.addModuleCleanup(folder.cleanup)
    home = Path(folder.name).resolve()
    rt_dir = home / "runtime"
    rt_dir.mkdir(parents=True, exist_ok=True)
    media_ptr_dir = home / "media-ptrs"
    media_ptr_dir.mkdir(parents=True, exist_ok=True)
    env = patch.dict(
        os.environ,
        HOME=str(home),
        FAST_HOST_RUNTIME_DIR=str(rt_dir),
        FAST_HOST_MEMORY_DB=str(home / "memory_index.db"),
        FAST_HOST_SPILL_DB=str(rt_dir / "fast-host-mcp-logs" / "spill_index.db"),
        FAST_HOST_AUDIT_LOG=str(rt_dir / "fast-host-mcp-audit.jsonl"),
    )
    env.start()
    unittest.addModuleCleanup(env.stop)
    unittest.addModuleCleanup(_evict_repo_modules, keep_on_teardown)
    unittest.addModuleCleanup(setattr, sys, "stdout", sys.stdout)
    unittest.addModuleCleanup(setattr, sys, "stderr", sys.stderr)

    import ops_verify_and_pack as ops_pack
    import server
    from core import execution, runtime, tool_registry as registry, workspace
    from gateway import proxy, routing
    from tools import batch as batch_mod, media as media_mod

    ptr_patch = patch.object(media_mod, "_LOCAL_MEDIA_PTR_DIR", media_ptr_dir)
    ptr_patch.start()
    unittest.addModuleCleanup(ptr_patch.stop)


class ToolRegistryTests(unittest.TestCase):
    def test_deterministic_sorted_derivation(self):
        entries = registry.get_registered_tools()
        names = [e.name for e in entries]
        self.assertEqual(names, sorted(names))
        self.assertEqual(len(names), 11)
        self.assertEqual(tuple(names), registry.get_expected_tool_names())
        self.assertEqual(list(registry.get_tool_map().keys()), names)
        self.assertEqual(ops_pack.EXPECTED_TOOLS, set(names))
        self.assertEqual([fn.__name__ for fn in server._TOOLS], names)
        self.assertEqual(list(batch_mod._TOOLS.keys()), [n for n in names if n != "batch"])

        sys_entry = registry.get_tool_map()["sys_info"]
        self.assertTrue(sys_entry.read_only_hint)
        self.assertFalse(registry.get_tool_map()["fs"].read_only_hint)

    def test_sandbox_wrap_and_parallel_classification(self):
        wrapped = lambda c: f"SB({c})"  # noqa: E731
        sh_args = {"command": "echo hi", "allow_outside": True}
        self.assertTrue(registry.maybe_wrap_sandbox_args("sh", sh_args, wrapped))
        self.assertEqual(sh_args["command"], "SB(echo hi)")

        sh_in = {"command": "echo hi", "allow_outside": False}
        self.assertFalse(registry.maybe_wrap_sandbox_args("sh", sh_in, wrapped))
        self.assertEqual(sh_in["command"], "echo hi")

        pty_args = {"action": "open", "allow_outside": True}
        self.assertTrue(registry.maybe_wrap_sandbox_args("pty_term", pty_args, wrapped))
        self.assertEqual(pty_args["command"], "SB(/bin/zsh -i)")

        pty_send = {"action": "send", "allow_outside": True, "command": "ls"}
        self.assertFalse(registry.maybe_wrap_sandbox_args("pty_term", pty_send, wrapped))

        self.assertTrue(registry.is_parallel_ro_call("fs", {"action": "read"}))
        self.assertTrue(registry.is_parallel_ro_call("gui", {"action": "read_image_crop"}))
        self.assertTrue(registry.is_parallel_ro_call("project", {}))  # default_action='list'
        self.assertTrue(registry.is_parallel_ro_call("sys_info", {}))  # default_action='ports'
        self.assertFalse(registry.is_parallel_ro_call("fs", {"action": "write"}))
        self.assertFalse(registry.is_parallel_ro_call("sh", {"command": "ls"}))

    def test_check_daemon_code_drift_scans_tools_and_server(self):
        import subprocess as _sp

        with tempfile.TemporaryDirectory(prefix="fhm_drift_") as td:
            fake_root = Path(td).resolve()
            for d in ("core", "tools", "gateway"):
                (fake_root / d).mkdir(parents=True, exist_ok=True)
            srv_py = fake_root / "server.py"
            cg_py = fake_root / "cloud_gateway.py"
            core_py = fake_root / "core" / "runtime.py"
            tool_py = fake_root / "tools" / "media.py"
            gw_py = fake_root / "gateway" / "proxy.py"
            for fp in (srv_py, cg_py, core_py, tool_py, gw_py):
                fp.write_text("# stub\n", encoding="utf-8")

            old_ts = time.time() - 3600.0
            for fp in (srv_py, cg_py, core_py, tool_py, gw_py):
                os.utime(fp, (old_ts, old_ts))

            started_str = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(old_ts + 600.0))

            def _fake_run(cmd, **kw):
                if cmd[0] == "lsof":
                    return _sp.CompletedProcess(cmd, 0, stdout="4242\n" if ":8788" in cmd[2] else "", stderr="")
                if cmd[0] == "ps":
                    return _sp.CompletedProcess(cmd, 0, stdout=f"  {started_str}\n", stderr="")
                return _sp.CompletedProcess(cmd, 0, stdout="", stderr="")

            # 1. Newer tools/media.py triggers drift detection
            new_ts = time.time()
            os.utime(tool_py, (new_ts, new_ts))
            with (
                patch.object(ops_pack, "MCP_DIR", fake_root),
                patch.object(ops_pack.subprocess, "run", side_effect=_fake_run),
            ):
                drifts_tool = ops_pack.check_daemon_code_drift()
            self.assertEqual(len(drifts_tool), 1)
            self.assertEqual(drifts_tool[0]["newest_source"], "tools/media.py")
            self.assertEqual(drifts_tool[0]["port"], 8788)

            # 2. Newer server.py triggers drift detection too
            os.utime(tool_py, (old_ts, old_ts))
            os.utime(srv_py, (new_ts + 1.0, new_ts + 1.0))
            with (
                patch.object(ops_pack, "MCP_DIR", fake_root),
                patch.object(ops_pack.subprocess, "run", side_effect=_fake_run),
            ):
                drifts_srv = ops_pack.check_daemon_code_drift()
            self.assertEqual(len(drifts_srv), 1)
            self.assertEqual(drifts_srv[0]["newest_source"], "server.py")


class ServerWireAndChannelTests(unittest.TestCase):
    def test_wire_tool_8kb_threshold_and_list_passthrough(self):
        small_payload = {"ok": True, "msg": "x" * 100}
        wrapped_small = server._wire_tool(lambda: small_payload)
        res_small = wrapped_small()
        self.assertFalse(res_small.is_error)
        self.assertEqual(res_small.structured_content, small_payload)
        self.assertEqual(json.loads(res_small.content[0].text), small_payload)

        # Boundary: UTF-8 length > 8192 omits structured_content while preserving compact TextContent
        big_payload = {"ok": True, "data": "文" * 3000}  # 9000+ UTF-8 bytes
        wrapped_big = server._wire_tool(lambda: big_payload)
        res_big = wrapped_big()
        self.assertFalse(res_big.is_error)
        self.assertIsNone(res_big.structured_content)
        self.assertGreater(len(res_big.content[0].text.encode("utf-8")), 8192)
        self.assertEqual(json.loads(res_big.content[0].text), big_payload)

        # End-to-end through server.mcp.call_tool without Pydantic ValidationError on >8KB payload
        proj = "wire-big-test"
        pdir = workspace._resolve_project_dir(proj)
        (pdir / "big.txt").write_text("line " + ("A" * 40) + "\n" * 1 + ("B" * 9000), encoding="utf-8")
        mcp_res = asyncio.run(
            server.mcp.call_tool("fs", {"action": "read", "project": proj, "path": "big.txt", "full": True})
        )
        self.assertFalse(mcp_res.is_error)
        self.assertIsNone(mcp_res.structured_content)
        parsed = json.loads(mcp_res.content[0].text)
        self.assertTrue(parsed["ok"])
        self.assertIn("B" * 200, parsed["content"])

        # List with error metadata sets is_error=True
        err_list = [TextContent(type="text", text='{"ok":false}'), ImageContent(type="image", mimeType="image/png", data="YQ==")]
        res_err_list = server._wire_tool(lambda: err_list)()
        self.assertTrue(res_err_list.is_error)
        self.assertIsNone(res_err_list.structured_content)
        self.assertEqual(len(res_err_list.content), 2)

    def test_asgi_cloud_agent_id_header_and_connector_identity(self):
        seen_channels: list[str] = []
        marked: list[str | None] = []

        async def fake_raw(scope, receive, send):
            seen_channels.append(runtime._CHANNEL_CTX.get())

        asgi = server._make_channel_asgi_app(fake_raw)

        async def invoke(header_val: bytes | None):
            headers = [(b"x-fast-host-channel", header_val)] if header_val is not None else []
            await asgi({"type": "http", "headers": headers}, None, None)

        with patch.object(server, "_mark_multi_agent_activity", side_effect=lambda ch=None: marked.append(ch)):
            asyncio.run(invoke(b"cloud:worker-42"))
            asyncio.run(invoke(b"cloud:bad/agent"))
            asyncio.run(invoke(b"bogus:w1"))
            asyncio.run(invoke(b"codex"))
            asyncio.run(invoke(None))

        self.assertEqual(seen_channels, ["cloud:worker-42", "cloud", "local", "codex", "local"])
        self.assertEqual(marked, ["cloud:worker-42"])

        # _connector_identity stamps CLOUD_NAME for cloud:<agent_id>
        class _FakeCtx:
            method = "initialize"

        async def _next(_ctx):
            return {"serverInfo": {"name": "fast-host-mcp", "title": "fast-host-mcp"}}

        tok = runtime._CHANNEL_CTX.set("cloud:worker-42")
        try:
            out = asyncio.run(server._connector_identity(_FakeCtx(), _next))
        finally:
            runtime._CHANNEL_CTX.reset(tok)
        self.assertEqual(out["serverInfo"]["name"], server.CLOUD_NAME)
        self.assertEqual(out["serverInfo"]["title"], server.CLOUD_NAME)


class RoutingAndProxyTests(unittest.TestCase):
    def test_routing_agent_id_extraction_strip_and_fallbacks(self):
        # 1. Explicit valid agent_id stripped from top-level args
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "fs", "arguments": {"action": "list", "agent_id": "Worker_01.a", "caller_device": "other"}},
        }
        fwd, reply, ch = routing.route_request_with_channel(json.dumps(req).encode(), Headers({}))
        self.assertIsNone(reply)
        self.assertEqual(ch, "cloud:Worker_01.a")
        parsed = json.loads(fwd)
        self.assertNotIn("agent_id", parsed["params"]["arguments"])
        self.assertNotIn("caller_device", parsed["params"]["arguments"])

        # 2. Invalid agent_id stripped, falls back to sanitized Mcp-Session-Id header
        req_bad = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "fs", "arguments": {"action": "list", "agent_id": "bad/id with spaces"}},
        }
        fwd2, reply2, ch2 = routing.route_request_with_channel(
            json.dumps(req_bad).encode(),
            Headers({"Mcp-Session-Id": "sess/alpha:99"}),
        )
        self.assertIsNone(reply2)
        self.assertEqual(ch2, "cloud:sess-alpha-99")
        self.assertNotIn("agent_id", json.loads(fwd2)["params"]["arguments"])

        # 3. No agent_id and no session header -> per-request req-<uuid8>
        req_plain = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "sys_info", "arguments": {"action": "telemetry"}},
        }
        raw_plain = json.dumps(req_plain).encode()
        fwd3, reply3, ch3 = routing.route_request_with_channel(raw_plain, Headers({}))
        self.assertIsNone(reply3)
        self.assertEqual(fwd3, raw_plain)
        self.assertRegex(ch3, r"^cloud:req-[0-9a-f]{8}$")

        # 4. Batch sub-call agent_id stripped too
        req_batch = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "batch",
                "arguments": {
                    "calls": [{"tool": "fs", "args": {"action": "list", "agent_id": "sub-7"}}],
                },
            },
        }
        fwd4, reply4, ch4 = routing.route_request_with_channel(json.dumps(req_batch).encode(), Headers({}))
        self.assertIsNone(reply4)
        self.assertEqual(ch4, "cloud:sub-7")
        self.assertNotIn("agent_id", json.loads(fwd4)["params"]["arguments"]["calls"][0]["args"])

        # 5. Backward-compatible route_request returns 2-tuple
        b_fwd, b_rep = routing.route_request(raw_plain, Headers({}))
        self.assertEqual((b_fwd, b_rep), (raw_plain, None))

    def test_tools_list_injects_agent_id_and_transform_uses_registry(self):
        obj = {
            "result": {
                "tools": [
                    {"name": "chrome", "description": "legacy", "inputSchema": {"properties": {}}},
                    {"name": "fs", "description": "file tool", "inputSchema": {"properties": {"action": {"type": "string"}}}},
                ]
            }
        }
        self.assertTrue(proxy._rewrite_tools_list_json(obj))
        tools = obj["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["fs"])
        props = tools[0]["inputSchema"]["properties"]
        self.assertIn("caller_device", props)
        self.assertIn("agent_id", props)
        self.assertEqual(props["agent_id"]["type"], "string")

        # Transform wraps both top-level and batch sh/pty_term allow_outside via shared registry helper
        with patch.object(proxy, "_wrap_sandbox_command", side_effect=lambda c: f"WRAPPED({c})"):
            batch_req = {
                "method": "tools/call",
                "params": {
                    "name": "batch",
                    "arguments": {
                        "calls": [
                            {"tool": "sh", "args": {"command": "id", "allow_outside": True}},
                            {"tool": "pty_term", "args": {"action": "open", "allow_outside": True}},
                        ]
                    },
                },
            }
            out_b, is_list = proxy._transform_request_body(json.dumps(batch_req).encode())
            self.assertFalse(is_list)
            calls = json.loads(out_b)["params"]["arguments"]["calls"]
            self.assertEqual(calls[0]["args"]["command"], "WRAPPED(id)")
            self.assertEqual(calls[1]["args"]["command"], "WRAPPED(/bin/zsh -i)")

    def test_proxy_keep_alive_pool_reuse_and_reconnect_retry(self):
        conn_seq_lock = threading.Lock()
        conn_counter = {"n": 0}
        drop_next = {"flag": False}

        class _KeepAliveHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                with conn_seq_lock:
                    conn_counter["n"] += 1
                    self._conn_seq = conn_counter["n"]

            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if drop_next["flag"]:
                    drop_next["flag"] = False
                    self.close_connection = True
                    return  # abruptly close without sending HTTP status -> RemoteDisconnected
                body = json.dumps({"ok": True, "conn_seq": self._conn_seq}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        self.addCleanup(proxy._reset_conn_pool)

        port = srv.server_address[1]
        proxy._reset_conn_pool()
        with patch.object(proxy, "UPSTREAM_HOST", "127.0.0.1"), patch.object(proxy, "UPSTREAM_PORT", port):
            st1, _, b1 = proxy._proxy_sync("POST", "/mcp", {"Content-Type": "application/json"}, b"{}")
            st2, _, b2 = proxy._proxy_sync("POST", "/mcp", {"Content-Type": "application/json"}, b"{}")
            self.assertEqual((st1, st2), (200, 200))
            # Same server-side TCP connection reused via persistent keep-alive pool!
            self.assertEqual(json.loads(b1)["conn_seq"], 1)
            self.assertEqual(json.loads(b2)["conn_seq"], 1)

            # Simulate upstream idle drop on idempotent read-only request -> 1 clean reconnect retry on TCP conn #2
            drop_next["flag"] = True
            ro_body = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            ).encode()
            st3, _, b3 = proxy._proxy_sync("POST", "/mcp", {"Content-Type": "application/json"}, ro_body)
            self.assertEqual(st3, 200)
            self.assertTrue(json.loads(b3)["ok"])
            self.assertEqual(json.loads(b3)["conn_seq"], 2)

            # Non-idempotent mutation MUST NOT blindly double-execute after post-send RemoteDisconnected!
            drop_next["flag"] = True
            mut_body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "sh", "arguments": {"command": "echo side-effect"}},
                }
            ).encode()
            with self.assertRaises(http.client.RemoteDisconnected):
                proxy._proxy_sync("POST", "/mcp", {"Content-Type": "application/json"}, mut_body)

    def test_bulkhead_per_project_limit_lightweight_unblocked_and_media_retry(self):
        active_sh = 0
        peak_sh = 0
        lock = threading.Lock()
        all_four_entered = threading.Event()
        release_sh = threading.Event()

        def fake_proxy(method, path, headers, body):
            nonlocal active_sh, peak_sh
            payload = json.loads(body.decode())
            tname = payload["params"]["name"]
            if tname == "sh":
                with lock:
                    active_sh += 1
                    peak_sh = max(peak_sh, active_sh)
                    if active_sh == 4:
                        all_four_entered.set()
                release_sh.wait(3.0)
                with lock:
                    active_sh -= 1
                return 200, [], b'{"ok":true,"tool":"sh"}'
            return 200, [], b'{"ok":true,"tool":"fs"}'

        sh_body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "sh", "arguments": {"project": "bh-proj", "command": "echo"}}}
        ).encode()
        fs_body = json.dumps(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "fs", "arguments": {"action": "read", "project": "bh-proj", "path": "a.txt"}}}
        ).encode()

        self.assertGreaterEqual(proxy._PROJECT_BULKHEAD_LIMIT, 16)
        self.assertGreaterEqual(proxy._MEDIA_BULKHEAD_LIMIT, 6)
        self.assertGreaterEqual(proxy._CONN_POOL_MAX, 64)
        self.assertEqual(proxy._classify_bulkhead(sh_body)[:2], ("project", "bh-proj"))
        self.assertEqual(proxy._classify_bulkhead(fs_body)[:2], (None, ""))

        with (
            patch.object(proxy, "_PROJECT_BULKHEAD_LIMIT", 4),
            patch.dict(proxy._PROJECT_SEMS, {}, clear=True),
            patch.dict(proxy._PROJECT_SEM_LIMITS, {}, clear=True),
            patch.object(proxy, "_proxy_sync", side_effect=fake_proxy),
        ):
            with ThreadPoolExecutor(max_workers=8) as pool:
                sh_futs = [
                    pool.submit(proxy._proxy_with_bulkhead, "project", "bh-proj", i, "POST", "/mcp", {}, sh_body)
                    for i in range(6)
                ]
                self.assertTrue(all_four_entered.wait(2.0))
                # While all 4 heavy sh slots are saturated, lightweight fs read finishes immediately!
                t0 = time.perf_counter()
                st_fs, _, _ = proxy._proxy_with_bulkhead(None, "", 99, "POST", "/mcp", {}, fs_body)
                self.assertEqual(st_fs, 200)
                self.assertLess(time.perf_counter() - t0, 0.5)
                time.sleep(0.05)
                self.assertEqual(peak_sh, 4)
                release_sh.set()
                for fut in sh_futs:
                    self.assertEqual(fut.result(3.0)[0], 200)
        self.assertEqual(peak_sh, 4)

        # Media bulkhead: max 2 concurrent + jittered retry on transient 429
        media_attempts = {"count": 0}
        media_body = json.dumps(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "fs", "arguments": {"action": "gen_image", "project": "bh-proj"}}}
        ).encode()
        self.assertEqual(proxy._classify_bulkhead(media_body)[:2], ("media", "global"))

        def flaky_media(method, path, headers, body):
            media_attempts["count"] += 1
            if media_attempts["count"] == 1:
                return 429, [], b'{"error":"rate_limit"}'
            return 200, [], b'{"ok":true}'

        with (
            patch.object(proxy, "_proxy_sync", side_effect=flaky_media),
            patch.object(proxy, "_MEDIA_RETRY_BASE_SEC", 0.005),
        ):
            st_m, _, body_m = proxy._proxy_with_bulkhead("media", "global", 7, "POST", "/mcp", {}, media_body)
        self.assertEqual(st_m, 200)
        self.assertEqual(media_attempts["count"], 2)
        self.assertTrue(json.loads(body_m)["ok"])

    def test_mcp_proxy_upstream_timeout_and_oserror_return_jsonrpc_200(self):
        from starlette.applications import Starlette
        from starlette.routing import Route
        from starlette.testclient import TestClient

        app = Starlette(routes=[Route("/mcp", proxy.mcp_proxy, methods=["POST", "OPTIONS", "GET"])])
        headers = {
            "Authorization": "Bearer test-tok",
            "Accept": "application/json, text/event-stream",
            "Origin": "https://gemini.google.com",
        }
        payload = {
            "jsonrpc": "2.0",
            "id": "req-timeout-42",
            "method": "tools/call",
            "params": {"name": "fs", "arguments": {"action": "list", "project": "p"}},
        }
        with (
            TestClient(app, base_url="http://127.0.0.1:8789") as client,
            patch.dict(proxy.STATE["access_tokens"], {"test-tok": {"expires_at": 4102444800}}),
        ):
            with patch.object(proxy, "_proxy_sync", side_effect=TimeoutError("upstream timed out")):
                r_to = client.post("/mcp", json=payload, headers=headers)
            self.assertEqual(r_to.status_code, 200)
            self.assertIn("access-control-allow-origin", {k.lower() for k in r_to.headers})
            body_to = r_to.json()
            self.assertEqual(body_to["jsonrpc"], "2.0")
            self.assertEqual(body_to["id"], "req-timeout-42")
            self.assertTrue(body_to["result"]["isError"])
            sc_to = body_to["result"]["structuredContent"]
            self.assertFalse(sc_to["ok"])
            self.assertEqual(sc_to["code"], "upstream_timeout")
            self.assertEqual(json.loads(body_to["result"]["content"][0]["text"]), sc_to)

            with patch.object(proxy, "_proxy_sync", side_effect=ConnectionRefusedError("8788 down")):
                r_os = client.post("/mcp", json=payload, headers=headers)
            self.assertEqual(r_os.status_code, 200)
            body_os = r_os.json()
            self.assertEqual(body_os["id"], "req-timeout-42")
            self.assertTrue(body_os["result"]["isError"])
            self.assertEqual(body_os["result"]["structuredContent"]["code"], "upstream_unavailable")


class BatchParallelAndMediaTests(unittest.TestCase):
    def setUp(self):
        self.proj = self._testMethodName
        self.root = workspace._resolve_project_dir(self.proj)
        self._orig_ts = runtime._LAST_MULTI_AGENT_TS
        self._orig_agents = dict(runtime._ACTIVE_AGENTS)
        self._orig_presence = dict(runtime._FILE_PRESENCE)
        runtime._LAST_MULTI_AGENT_TS = 0.0
        runtime._ACTIVE_AGENTS.clear()
        runtime._FILE_PRESENCE.clear()
        for i in range(4):
            (self.root / f"f{i}.txt").write_text(f"content-{i}\n", encoding="utf-8")

    def tearDown(self):
        runtime._LAST_MULTI_AGENT_TS = self._orig_ts
        runtime._ACTIVE_AGENTS.clear()
        runtime._ACTIVE_AGENTS.update(self._orig_agents)
        runtime._FILE_PRESENCE.clear()
        runtime._FILE_PRESENCE.update(self._orig_presence)

    def test_parallel_read_only_concurrency_ordering_and_context_propagation(self):
        barrier = threading.Barrier(3, timeout=3.0)
        seen_ctx: dict[int, str] = {}
        orig_invoke = batch_mod._invoke

        def tracked_invoke(item):
            idx = int(item["args"]["path"][1])
            seen_ctx[idx] = runtime._CHANNEL_CTX.get()
            barrier.wait()
            return orig_invoke(item)

        calls = [
            {"tool": "fs", "args": {"action": "read", "project": self.proj, "path": f"f{i}.txt", "force": True}}
            for i in range(3)
        ]
        tok = runtime._CHANNEL_CTX.set("cloud:worker-9")
        try:
            with patch.object(batch_mod, "_invoke", side_effect=tracked_invoke):
                res = server.batch(calls=calls, parallel=True)
        finally:
            runtime._CHANNEL_CTX.reset(tok)

        self.assertIsInstance(res, dict)
        self.assertTrue(res["ok"], res)
        self.assertEqual([r["index"] for r in res["results"]], [0, 1, 2])
        for i in range(3):
            self.assertIn(f"content-{i}", res["results"][i]["result"]["content"])
            self.assertEqual(seen_ctx[i], "cloud:worker-9")

    def test_parallel_mixed_serializes_mutations_and_harmonizes_aliases(self):
        order: list[str] = []
        orig_invoke = batch_mod._invoke

        def record_invoke(item):
            order.append(f"{item['tool']}:{item['args'].get('action')}:{item['args'].get('path', '')}")
            return orig_invoke(item)

        calls = [
            {"tool": "fs", "args": {"action": "read", "slug": self.proj, "path": "f0.txt", "force": True}},
            {"tool": "fs", "args": {"action": "read", "project": self.proj, "path": "f1.txt", "force": True}},
            {"tool": "fs", "args": {"action": "write", "project": self.proj, "path": "mut.txt", "content": "v1"}},
            {"tool": "fs", "args": {"action": "read", "project": self.proj, "path": "mut.txt", "force": True}},
        ]
        with patch.object(batch_mod, "_invoke", side_effect=record_invoke):
            res = server.batch(calls=calls, parallel=True)
        self.assertTrue(res["ok"], res)
        # Mutation MUST run after first 2 RO reads and before the final read of mut.txt
        self.assertEqual(order.index("fs:write:mut.txt"), 2)
        self.assertEqual(order[3], "fs:read:mut.txt")
        self.assertIn("v1", res["results"][3]["result"]["content"])

        # Project tool accepts 'project' alias -> 'slug'
        alias_res = server.batch(calls=[{"tool": "project", "args": {"action": "list", "project": self.proj}}])
        self.assertTrue(alias_res["ok"], alias_res)

    def test_batch_image_content_passthrough_multiple_images_and_plain_dict_without_images(self):
        p1 = self.root / "img1.png"
        p2 = self.root / "img2.png"
        p1.write_bytes(b"fake1")
        p2.write_bytes(b"fake2")
        fake1 = ImageContent(type="image", mimeType="image/png", data="MQ==")
        fake2 = ImageContent(type="image", mimeType="image/png", data="Mg==")

        def fake_enc(path, **kw):
            return (fake1, {"image_attached": True}) if Path(path).name == "img1.png" else (fake2, {"image_attached": True})

        calls = [
            {"tool": "fs", "args": {"action": "read_image", "project": self.proj, "path": "img1.png"}},
            {"tool": "fs", "args": {"action": "read", "project": self.proj, "path": "f0.txt", "force": True}},
            {"tool": "fs", "args": {"action": "read_image", "project": self.proj, "path": "img2.png"}},
        ]
        with patch.object(media_mod, "_encode_image_content", side_effect=fake_enc):
            out = server.batch(calls=calls, parallel=True)
        self.assertIsInstance(out, list)
        self.assertEqual(len(out), 3)
        self.assertIsInstance(out[0], TextContent)
        self.assertEqual(out[1], fake1)
        self.assertEqual(out[2], fake2)
        summary = json.loads(out[0].text)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["executed"], 3)
        self.assertTrue(summary["results"][0]["result"]["image_attached"])
        self.assertTrue(summary["results"][2]["result"]["image_attached"])

        # Without images -> plain dict returned
        plain = server.batch(calls=[{"tool": "fs", "args": {"action": "list", "project": self.proj}}])
        self.assertIsInstance(plain, dict)
        self.assertTrue(plain["ok"])


class FilesystemEtagTruncationAndSlimTests(unittest.TestCase):
    def setUp(self):
        self.proj = self._testMethodName
        self.root = workspace._resolve_project_dir(self.proj)
        self._orig_ts = runtime._LAST_MULTI_AGENT_TS
        self._orig_agents = dict(runtime._ACTIVE_AGENTS)
        self._orig_presence = dict(runtime._FILE_PRESENCE)
        runtime._LAST_MULTI_AGENT_TS = 0.0
        runtime._ACTIVE_AGENTS.clear()
        runtime._FILE_PRESENCE.clear()

    def tearDown(self):
        runtime._LAST_MULTI_AGENT_TS = self._orig_ts
        runtime._ACTIVE_AGENTS.clear()
        runtime._ACTIVE_AGENTS.update(self._orig_agents)
        runtime._FILE_PRESENCE.clear()
        runtime._FILE_PRESENCE.update(self._orig_presence)

    def test_large_file_truncation_marker_outline_and_full_override(self):
        lines = ["def fn_alpha():", "    return 1"] + [f"val_{i} = {i}" for i in range(1, 2000)] + ["def fn_omega():", "    return 2"]
        big = self.root / "large_mod.py"
        big.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Asking for end_line=2000 without full=True caps safely at <=1500 lines and emits truncation marker
        r_win = server.fs(action="read", project=self.proj, path="large_mod.py", start_line=1, end_line=2000)
        self.assertTrue(r_win["ok"], r_win)
        self.assertTrue(r_win["truncated"])
        self.assertEqual(r_win["next_offset"], 1501)
        self.assertIn("[TRUNCATED: 原始 2003 行 /", r_win["content"])
        self.assertIn(str(big), r_win["content"])
        self.assertTrue(any(s["name"] == "fn_omega" for s in r_win.get("outline", [])))

        # full=True returns full file without truncation marker (and distinct extra_key does not ETag-collide)
        r_full = server.fs(action="read", project=self.proj, path="large_mod.py", full=True)
        self.assertTrue(r_full["ok"], r_full)
        self.assertFalse(r_full.get("unchanged", False))
        self.assertNotIn("[TRUNCATED:", r_full["content"])
        self.assertIn("2003:     return 2", r_full["content"])

    def test_etag_dedup_force_bypass_and_write_invalidation(self):
        fp = self.root / "etag.txt"
        fp.write_text("hello etag world\n", encoding="utf-8")

        r1 = server.fs(action="read", project=self.proj, path="etag.txt")
        self.assertTrue(r1["ok"])
        self.assertFalse(r1.get("unchanged", False))
        self.assertIn("hello etag world", r1["content"])

        # 2nd read -> compact unchanged receipt
        r2 = server.fs(action="read", project=self.proj, path="etag.txt")
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["unchanged"])
        self.assertNotIn("content", r2)
        self.assertEqual(r2["sha256"], r1["sha256"])

        # force=True bypasses dedup
        r3 = server.fs(action="read", project=self.proj, path="etag.txt", force=True)
        self.assertTrue(r3["ok"])
        self.assertFalse(r3.get("unchanged", False))
        self.assertIn("hello etag world", r3["content"])

        # Mutating file invalidates ETag
        w = server.fs(action="write", project=self.proj, path="etag.txt", content="updated body\n", expected_sha256=r1["sha256"])
        self.assertTrue(w["ok"])
        r4 = server.fs(action="read", project=self.proj, path="etag.txt")
        self.assertFalse(r4.get("unchanged", False))
        self.assertIn("updated body", r4["content"])

    def test_receipt_slimming_verbose_flag_and_solo_zero_peers(self):
        fp = self.root / "slim.py"
        fp.write_text("a = 1\n" + ("x = 0\n" * 80), encoding="utf-8")

        # Slim write/patch omit diff unless verbose=True; solo mode has zero _peers
        p_slim = server.fs(action="patch", project=self.proj, path="slim.py", target="a = 1", replacement="a = 2")
        self.assertTrue(p_slim["ok"])
        self.assertNotIn("diff", p_slim)
        self.assertNotIn("_peers", p_slim)

        p_verb = server.fs(action="patch", project=self.proj, path="slim.py", target="a = 2", replacement="a = 3", verbose=True)
        self.assertTrue(p_verb["ok"])
        self.assertIn("diff", p_verb)
        self.assertIn("+a = 3", p_verb["diff"])

        # Large preview_edits diff is slimmed <= 2048 chars when verbose=False, full when verbose=True
        big_rep = "\n".join(f"line_{i} = 'payload_{i:04d}_abcdefghij'" for i in range(120))
        edits = json.dumps([{"path": "slim.py", "target": "a = 3", "replacement": big_rep}])
        prev_slim = server.fs(action="preview_edits", project=self.proj, edits_json=edits, verbose=False)
        prev_verb = server.fs(action="preview_edits", project=self.proj, edits_json=edits, verbose=True)
        self.assertLessEqual(len(prev_slim["files"][0]["diff"]), 2048)
        self.assertTrue(prev_slim["files"][0]["diff_truncated"])
        self.assertGreater(len(prev_verb["files"][0]["diff"]), 2048)

        # End-to-end multi-agent _peers integration with core.runtime (solo has zero _peers!)
        self.assertFalse(runtime.is_multi_agent_active())
        r_solo = server.fs(action="read", project=self.proj, path="slim.py", force=True)
        self.assertNotIn("_peers", r_solo)

        tok_w2 = runtime._CHANNEL_CTX.set("cloud:w2")
        try:
            r_w2 = server.fs(action="read", project=self.proj, path="slim.py", force=True)
            self.assertTrue(r_w2["ok"])
            p_w2 = server.fs(
                action="patch",
                project=self.proj,
                path="slim.py",
                target="a = 3",
                replacement="a = 4",
                expected_sha256=r_w2["sha256"],
            )
            self.assertTrue(p_w2["ok"], p_w2)
        finally:
            runtime._CHANNEL_CTX.reset(tok_w2)

        tok_w1 = runtime._CHANNEL_CTX.set("cloud:w1")
        try:
            r_peer = server.fs(action="read", project=self.proj, path="slim.py", force=True)
        finally:
            runtime._CHANNEL_CTX.reset(tok_w1)
        self.assertIn("_peers", r_peer)
        self.assertIn("w2", r_peer["_peers"])
        self.assertLess(len(r_peer["_peers"]), 40)

    def test_graceful_missing_subdir_list_find_eof_read_chunk_and_dir_outline(self):
        # 1. list / find on non-existent relative subdir inside valid project -> ok=True, exists=False, entries=[]
        ls_miss = server.fs(action="list", project=self.proj, path="missing/subdir")
        self.assertTrue(ls_miss["ok"], ls_miss)
        self.assertIs(ls_miss["exists"], False)
        self.assertEqual(ls_miss["entries"], [])
        self.assertEqual(ls_miss["items"], [])

        fd_miss = server.fs(action="find", project=self.proj, path="missing/subdir", pattern="*.py")
        self.assertTrue(fd_miss["ok"], fd_miss)
        self.assertIs(fd_miss["exists"], False)
        self.assertEqual(fd_miss["entries"], [])
        self.assertEqual(fd_miss["files"], [])

        # Traversal outside project still rejected by fence
        ls_esc = server.fs(action="list", project=self.proj, path="../escape")
        self.assertFalse(ls_esc["ok"])

        # 2. read_chunk at/past EOF returns ok=True, content="", eof=True (never invalid_range)
        fp = self.root / "short.txt"
        fp.write_bytes(b"hello")
        eof_exact = server.fs(action="read_chunk", project=self.proj, path="short.txt", offset_bytes=5)
        self.assertTrue(eof_exact["ok"], eof_exact)
        self.assertEqual(eof_exact["content"], "")
        self.assertTrue(eof_exact["eof"])
        self.assertEqual(eof_exact["offset_bytes"], 5)
        self.assertEqual(eof_exact["size_bytes"], 5)

        eof_past = server.fs(action="read_chunk", project=self.proj, path="short.txt", offset_bytes=999, max_bytes=32768)
        self.assertTrue(eof_past["ok"], eof_past)
        self.assertEqual(eof_past["content"], "")
        self.assertTrue(eof_past["eof"])
        self.assertEqual(eof_past["offset_bytes"], 999)
        self.assertEqual(eof_past["size_bytes"], 5)

        # 3. outline on a directory delegates cleanly to codeintel directory map
        pkg_dir = self.root / "pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "mod_a.py").write_text("class AlphaWidget:\n    def render_widget(self):\n        return 1\n", encoding="utf-8")
        dir_out = server.fs(action="outline", project=self.proj, path="pkg")
        self.assertTrue(dir_out["ok"], dir_out)
        self.assertTrue(dir_out.get("is_directory"))
        self.assertIn("AlphaWidget", dir_out.get("map", ""))
        self.assertIn("mod_a.py", dir_out.get("map", ""))


class PtyLifecycleAndOAuthHardeningTests(unittest.TestCase):
    def setUp(self):
        self.proj = self._testMethodName
        self.root = workspace._resolve_project_dir(self.proj)

    def test_pty_limit_idle_reaper_snapshot_and_shutdown_cleanup(self):
        from tools import shell as shell_mod

        self.assertGreaterEqual(shell_mod.MAX_PTY_SESSIONS, 64)
        self.addCleanup(shell_mod._shutdown_all_pty_sessions)
        shell_mod._shutdown_all_pty_sessions()

        with patch.object(shell_mod, "MAX_PTY_SESSIONS", 2):
            r1 = shell_mod.pty_term(action="open", name="s1", command="/bin/sh", wait_ms=80, project=self.proj)
            r2 = shell_mod.pty_term(action="open", name="s2", command="/bin/sh", wait_ms=80, project=self.proj)
            self.assertTrue(r1["ok"], r1)
            self.assertTrue(r2["ok"], r2)

            # 3rd session rejected cleanly when at MAX_PTY_SESSIONS
            r3 = shell_mod.pty_term(action="open", name="s3", command="/bin/sh", wait_ms=80, project=self.proj)
            self.assertFalse(r3["ok"])
            self.assertEqual(r3["code"], "pty_limit_reached")

            snap = shell_mod.snapshot_pty_sessions()
            self.assertEqual(len(snap), 2)
            skey1 = shell_mod._pty_storage_key("s1", self.root)
            skey2 = shell_mod._pty_storage_key("s2", self.root)
            fd1 = runtime._PTY[skey1]["master_fd"]
            fd2 = runtime._PTY[skey2]["master_fd"]

            # Age s1 past idle TTL -> reaper terminates and closes FD without touching s2
            runtime._PTY[skey1]["last_activity"] = time.monotonic() - (shell_mod.PTY_IDLE_TTL_SEC + 10.0)
            reaped = shell_mod._reap_idle_pty_sessions()
            self.assertEqual(reaped, [skey1])
            self.assertNotIn(skey1, runtime._PTY)
            self.assertIn(skey2, runtime._PTY)
            if fd1 is not None:
                with self.assertRaises(OSError):
                    os.fstat(fd1)

            # Opening s3 now succeeds after slot freed by idle reaper
            r3_ok = shell_mod.pty_term(action="open", name="s3", command="/bin/sh", wait_ms=80, project=self.proj)
            self.assertTrue(r3_ok["ok"], r3_ok)

            # _shutdown_all_pty_sessions closes all remaining sessions and FDs cleanly
            closed_n = shell_mod._shutdown_all_pty_sessions()
            self.assertEqual(closed_n, 2)
            self.assertEqual(len(runtime._PTY), 0)
            if fd2 is not None:
                with self.assertRaises(OSError):
                    os.fstat(fd2)

    @unittest.skipIf(os.name == "nt", "POSIX pipe incremental UTF-8 PTY reader test")
    def test_pty_incremental_utf8_multibyte_decoding_across_chunks_and_ansi_strip(self):
        from tools import shell as shell_mod

        r_fd, w_fd = os.pipe()
        sess: dict = {
            "master_fd": r_fd,
            "proc": None,
            "buf": "",
            "delta": "",
            "closed": False,
            "lock": threading.Lock(),
            "last_activity": time.monotonic(),
        }
        t = threading.Thread(target=shell_mod._pty_reader_loop, args=(sess,), daemon=True)
        t.start()
        try:
            payload = "你好世界🚀UTF8".encode("utf-8")
            # Feed 1 byte at a time so every multi-byte UTF-8 char splits across os.read() calls!
            for idx in range(len(payload)):
                os.write(w_fd, payload[idx : idx + 1])
                time.sleep(0.005)
        finally:
            os.close(w_fd)
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(sess["buf"], "你好世界🚀UTF8")
        self.assertNotIn("\ufffd", sess["buf"])
        self.assertTrue(sess["closed"])
        self.assertIsNone(sess["master_fd"])

        # ANSI stripper also removes DCS/APC sequences and stray bare CR
        raw_ansi = "\x1bP1+r544e\x1b\\hello\x1b_G=1\x1b\\world\r!"
        self.assertEqual(shell_mod._strip_ansi(raw_ansi), "helloworld!")

    def test_oauth_atomic_save_eviction_client_auth_csrf_and_rate_limit(self):
        from starlette.applications import Starlette
        from starlette.routing import Route
        from starlette.testclient import TestClient

        from gateway import oauth

        state_path = home / f"{self._testMethodName}_oauth_state.json"
        fresh_state = {
            "owner_passphrase": "secret-pass-42",
            "static_client_id": "fast-host-mcp-client",
            "static_client_secret": "static-sec-99",
            "clients": {
                "fast-host-mcp-client": {
                    "client_id": "fast-host-mcp-client",
                    "client_secret": "static-sec-99",
                    "client_name": "Static Client",
                    "redirect_uris": ["https://gemini.google.com/oauth-redirect"],
                    "token_endpoint_auth_method": "client_secret_post",
                }
            },
            "codes": {},
            "access_tokens": {},
            "refresh_tokens": {},
        }
        app = Starlette(
            routes=[
                Route("/oauth/register", oauth.oauth_register, methods=["POST"]),
                Route("/oauth/authorize", oauth.oauth_authorize, methods=["GET", "POST"]),
                Route("/oauth/token", oauth.oauth_token, methods=["POST"]),
                Route("/oauth/revoke", oauth.oauth_revoke, methods=["POST"]),
            ]
        )

        with (
            patch.object(oauth, "STATE_FILE", state_path),
            patch.object(oauth, "STATE", fresh_state),
            patch.dict(oauth._AUTH_CSRF_TOKENS, {}, clear=True),
            patch.dict(oauth._RATE_BUCKETS, {}, clear=True),
        ):
            # 1. Atomic concurrent _save_state (0o600, valid JSON, zero leftover .tmp files)
            def _writer(idx: int) -> None:
                with oauth._STATE_LOCK:
                    fresh_state["codes"][f"c{idx}"] = {
                        "client_id": "fast-host-mcp-client",
                        "created_at": 1000 + idx,
                        "expires_at": int(time.time()) + 300,
                    }
                    oauth._save_state(fresh_state)

            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(_writer, range(12)))
            self.assertTrue(state_path.is_file())
            self.assertEqual(state_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(state_path.parent.glob(".oauth_state.*.tmp")), [])
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(loaded["codes"]), 12)

            # 2. Capacity eviction (oldest-first) on codes/access_tokens/refresh_tokens
            now = int(time.time())
            fresh_state["codes"] = {
                f"code_{i:03d}": {"client_id": "fast-host-mcp-client", "created_at": i, "expires_at": now + 300}
                for i in range(oauth.MAX_CODES + 10)
            }
            fresh_state["access_tokens"] = {
                f"at_{i:03d}": {"client_id": "fast-host-mcp-client", "created_at": i, "expires_at": now + 3600}
                for i in range(oauth.MAX_ACCESS_TOKENS + 5)
            }
            fresh_state["refresh_tokens"] = {
                f"rt_{i:03d}": {"client_id": "fast-host-mcp-client", "created_at": now - 1000 + i}
                for i in range(oauth.MAX_REFRESH_TOKENS + 4)
            }
            oauth._prune_state(fresh_state)
            self.assertEqual(len(fresh_state["codes"]), oauth.MAX_CODES)
            self.assertNotIn("code_000", fresh_state["codes"])
            self.assertIn(f"code_{oauth.MAX_CODES + 9:03d}", fresh_state["codes"])
            self.assertEqual(len(fresh_state["access_tokens"]), oauth.MAX_ACCESS_TOKENS)
            self.assertNotIn("at_000", fresh_state["access_tokens"])
            self.assertEqual(len(fresh_state["refresh_tokens"]), oauth.MAX_REFRESH_TOKENS)
            self.assertNotIn("rt_000", fresh_state["refresh_tokens"])

            with TestClient(app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50000), follow_redirects=False) as client:
                # 3. /oauth/authorize single-use CSRF validation
                q = "client_id=fast-host-mcp-client&redirect_uri=https://gemini.google.com/oauth-redirect&response_type=code&state=s1"
                form_base = {
                    "client_id": "fast-host-mcp-client",
                    "redirect_uri": "https://gemini.google.com/oauth-redirect",
                    "response_type": "code",
                    "state": "s1",
                    "passphrase": "secret-pass-42",
                }
                # Missing CSRF -> 403
                r_no_csrf = client.post("/oauth/authorize", data=form_base)
                self.assertEqual(r_no_csrf.status_code, 403)
                # GET renders hidden csrf_token
                r_get = client.get(f"/oauth/authorize?{q}")
                self.assertEqual(r_get.status_code, 200)
                m_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_get.text)
                self.assertIsNotNone(m_csrf)
                csrf_tok = m_csrf.group(1)
                # Valid POST with CSRF -> 302 with ?code=...
                r_ok = client.post("/oauth/authorize", data={**form_base, "csrf_token": csrf_tok})
                self.assertEqual(r_ok.status_code, 302)
                m_code = re.search(r"[?&]code=([^&]+)", r_ok.headers["location"])
                self.assertIsNotNone(m_code)
                auth_code = m_code.group(1)
                # Replaying the same single-use CSRF token -> 403
                r_replay = client.post("/oauth/authorize", data={**form_base, "csrf_token": csrf_tok})
                self.assertEqual(r_replay.status_code, 403)

                # 4. /oauth/token rejects unknown or empty client_id with 401 invalid_client
                r_unk = client.post(
                    "/oauth/token",
                    data={"grant_type": "authorization_code", "client_id": "ghost-client", "code": auth_code},
                )
                self.assertEqual(r_unk.status_code, 401)
                self.assertEqual(r_unk.json()["error"], "invalid_client")

                r_empty = client.post(
                    "/oauth/token",
                    data={"grant_type": "authorization_code", "code": auth_code},
                )
                self.assertEqual(r_empty.status_code, 401)
                self.assertEqual(r_empty.json()["error"], "invalid_client")

                r_bad_sec = client.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "client_id": "fast-host-mcp-client",
                        "client_secret": "wrong",
                        "code": auth_code,
                    },
                )
                self.assertEqual(r_bad_sec.status_code, 401)

                # Malformed JSON on /oauth/token and /oauth/revoke returns 400 invalid_request (never 500)
                r_mal_tok = client.post(
                    "/oauth/token",
                    content=b"{bad json",
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(r_mal_tok.status_code, 400)
                self.assertEqual(r_mal_tok.json()["error"], "invalid_request")
                r_mal_rev = client.post(
                    "/oauth/revoke",
                    content=b"[1,2,3]",
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(r_mal_rev.status_code, 400)
                self.assertEqual(r_mal_rev.json()["error"], "invalid_request")

                # Valid confidential client exchange succeeds
                r_tok = client.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "client_id": "fast-host-mcp-client",
                        "client_secret": "static-sec-99",
                        "code": auth_code,
                    },
                )
                self.assertEqual(r_tok.status_code, 200)
                self.assertTrue(r_tok.json()["access_token"].startswith("fh_at_"))

                # Expired refresh_token (> REFRESH_TOKEN_TTL_SEC) is rejected AND deleted from STATE
                expired_rt = "fh_rt_expired_wave_b4"
                fresh_state["refresh_tokens"][expired_rt] = {
                    "client_id": "fast-host-mcp-client",
                    "scope": "mcp",
                    "created_at": int(time.time()) - oauth.REFRESH_TOKEN_TTL_SEC - 60,
                }
                r_exp_rt = client.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "client_id": "fast-host-mcp-client",
                        "client_secret": "static-sec-99",
                        "refresh_token": expired_rt,
                    },
                )
                self.assertEqual(r_exp_rt.status_code, 400)
                self.assertEqual(r_exp_rt.json()["error"], "invalid_grant")
                self.assertNotIn(expired_rt, fresh_state["refresh_tokens"])

                # 5. Per-IP sliding-window rate limiting on /oauth/register, /oauth/revoke, /oauth/authorize POST, /oauth/token
                oauth._RATE_BUCKETS.clear()
                with (
                    patch.object(oauth, "OAUTH_REGISTER_RATE_LIMIT", 2),
                    patch.object(oauth, "OAUTH_REVOKE_RATE_LIMIT", 2),
                    patch.object(oauth, "OAUTH_AUTHORIZE_RATE_LIMIT", 2),
                    patch.object(oauth, "OAUTH_TOKEN_RATE_LIMIT", 2),
                ):
                    reg_body = {"client_name": "RL", "redirect_uris": ["https://gemini.google.com/oauth-redirect"]}
                    self.assertEqual(
                        client.post("/oauth/register", json=reg_body, headers={"X-Forwarded-For": "203.0.113.10"}).status_code,
                        201,
                    )
                    self.assertEqual(
                        client.post("/oauth/register", json=reg_body, headers={"X-Forwarded-For": "203.0.113.10"}).status_code,
                        201,
                    )
                    r_rl = client.post("/oauth/register", json=reg_body, headers={"X-Forwarded-For": "203.0.113.10"})
                    self.assertEqual(r_rl.status_code, 429)
                    self.assertEqual(r_rl.json()["error"], "rate_limit_exceeded")
                    # Different IP (trusted via loopback proxy XFF) is unaffected
                    self.assertEqual(
                        client.post("/oauth/register", json=reg_body, headers={"X-Forwarded-For": "203.0.113.11"}).status_code,
                        201,
                    )

                    self.assertEqual(
                        client.post("/oauth/revoke", json={"token": "x"}, headers={"X-Forwarded-For": "203.0.113.20"}).status_code,
                        200,
                    )
                    self.assertEqual(
                        client.post("/oauth/revoke", json={"token": "y"}, headers={"X-Forwarded-For": "203.0.113.20"}).status_code,
                        200,
                    )
                    r_rev_rl = client.post("/oauth/revoke", json={"token": "z"}, headers={"X-Forwarded-For": "203.0.113.20"})
                    self.assertEqual(r_rev_rl.status_code, 429)

                    # /oauth/authorize POST rate limiting
                    self.assertEqual(
                        client.post("/oauth/authorize", data=form_base, headers={"X-Forwarded-For": "203.0.113.30"}).status_code,
                        403,
                    )
                    self.assertEqual(
                        client.post("/oauth/authorize", data=form_base, headers={"X-Forwarded-For": "203.0.113.30"}).status_code,
                        403,
                    )
                    r_auth_rl = client.post("/oauth/authorize", data=form_base, headers={"X-Forwarded-For": "203.0.113.30"})
                    self.assertEqual(r_auth_rl.status_code, 429)

                    # /oauth/token rate limiting
                    tok_hdr = {"X-Forwarded-For": "203.0.113.40"}
                    self.assertEqual(client.post("/oauth/token", data={"grant_type": "x"}, headers=tok_hdr).status_code, 401)
                    self.assertEqual(client.post("/oauth/token", data={"grant_type": "x"}, headers=tok_hdr).status_code, 401)
                    r_tok_rl = client.post("/oauth/token", data={"grant_type": "x"}, headers=tok_hdr)
                    self.assertEqual(r_tok_rl.status_code, 429)

            # 6. Non-loopback client cannot spoof X-Forwarded-For to bypass rate limit
            oauth._RATE_BUCKETS.clear()
            with (
                patch.object(oauth, "OAUTH_TOKEN_RATE_LIMIT", 2),
                TestClient(app, base_url="http://127.0.0.1:8789", client=("198.51.100.77", 50000), follow_redirects=False) as ext_client,
            ):
                self.assertEqual(ext_client.post("/oauth/token", data={"grant_type": "x"}, headers={"X-Forwarded-For": "1.1.1.1"}).status_code, 401)
                self.assertEqual(ext_client.post("/oauth/token", data={"grant_type": "x"}, headers={"X-Forwarded-For": "2.2.2.2"}).status_code, 401)
                r_spoof = ext_client.post("/oauth/token", data={"grant_type": "x"}, headers={"X-Forwarded-For": "3.3.3.3"})
                self.assertEqual(r_spoof.status_code, 429)

    def test_dashboard_timing_safe_csrf_and_tail_lines_validation(self):
        from starlette.applications import Starlette
        from starlette.routing import Route
        from starlette.testclient import TestClient

        from gateway import dashboard

        app = Starlette(routes=[Route("/api/action", dashboard.dashboard_api_action, methods=["POST"])])
        captured: list[tuple[str, dict]] = []

        def _fake_upstream(tool_name: str, args: dict):
            captured.append((tool_name, args))
            return {"ok": True, "lines": args.get("tail_lines")}

        with (
            patch.object(dashboard, "_DASHBOARD_CSRF", "wave-b4-csrf-token"),
            patch.object(dashboard, "_call_upstream_dashboard_tool", side_effect=_fake_upstream),
            patch.object(dashboard.secrets, "compare_digest", wraps=dashboard.secrets.compare_digest) as cmp_spy,
            TestClient(app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50000)) as client,
        ):
            r_bad_csrf = client.post(
                "/api/action",
                json={"op": "bg_logs", "name": "j1"},
                headers={"x-dashboard-token": "wrong-token"},
            )
            self.assertEqual(r_bad_csrf.status_code, 403)
            self.assertEqual(r_bad_csrf.json()["error"], "invalid_csrf_token")
            self.assertGreaterEqual(cmp_spy.call_count, 1)

            for bad_tl in ("not-a-number", True):
                r_bad_tl = client.post(
                    "/api/action",
                    json={"op": "bg_logs", "name": "j1", "tail_lines": bad_tl},
                    headers={"x-dashboard-token": "wave-b4-csrf-token"},
                )
                self.assertEqual(r_bad_tl.status_code, 400)
                self.assertEqual(r_bad_tl.json()["error"], "invalid_tail_lines")

            r_ok_tl = client.post(
                "/api/action",
                json={"op": "bg_logs", "name": "j1", "tail_lines": "250"},
                headers={"x-dashboard-token": "wave-b4-csrf-token"},
            )
            self.assertEqual(r_ok_tl.status_code, 200)
            self.assertEqual(captured[-1][1]["tail_lines"], 250)


if __name__ == "__main__":
    unittest.main()
