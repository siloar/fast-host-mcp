"""Authenticated MCP transport, cloud descriptions and upstream connection."""

from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import json
import os
import shlex
import time
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from gateway.oauth import STATE, _cors_headers, _origin, _origin_allowed
from gateway.routing import DEVICE_SCHEMA, REMOTE_PREFIX, route_request

UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 8788
UPSTREAM_PATH = "/mcp"


SANDBOX_PROFILE = str(Path(__file__).resolve().parents[1] / "workspace_sandbox.sb")


def _wrap_sandbox_command(cmd: str) -> str:
    if os.name == "nt" or not cmd or not cmd.strip():
        return cmd
    if not Path(SANDBOX_PROFILE).is_file():
        return cmd
    return f"/usr/bin/sandbox-exec -f {shlex.quote(SANDBOX_PROFILE)} /bin/zsh -fc {shlex.quote(cmd)}"


def _transform_request_body(body: bytes) -> tuple[bytes, bool]:
    """Wrap remote `sh` calls in macOS Seatbelt sandbox; flag if request is `tools/list`."""
    if not body:
        return body, False
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return body, False

    if not isinstance(payload, dict):
        return body, False

    method = payload.get("method", "")
    if method == "tools/list":
        return body, True

    if method == "tools/call":
        params = payload.get("params")
        if isinstance(params, dict):
            name = params.get("name")
            args = params.get("arguments")
            if name == "sh" and isinstance(args, dict) and isinstance(args.get("command"), str):
                if args.get("allow_outside") is True:
                    args["command"] = _wrap_sandbox_command(args["command"])
                    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), False
            if name == "pty_term" and isinstance(args, dict) and args.get("action") == "open":
                if args.get("allow_outside") is True:
                    raw_cmd = (
                        args.get("command")
                        if isinstance(args.get("command"), str) and args.get("command")
                        else "/bin/zsh -i"
                    )
                    args["command"] = _wrap_sandbox_command(raw_cmd)
                    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), False
            if name == "batch" and isinstance(args, dict) and isinstance(args.get("calls"), list):
                changed = False
                for item in args["calls"]:
                    if not isinstance(item, dict):
                        continue
                    tname = item.get("tool")
                    sub_args = item.get("args")
                    if (
                        tname == "sh"
                        and isinstance(sub_args, dict)
                        and isinstance(sub_args.get("command"), str)
                        and sub_args.get("allow_outside") is True
                    ):
                        sub_args["command"] = _wrap_sandbox_command(sub_args["command"])
                        changed = True
                    elif (
                        tname == "pty_term"
                        and isinstance(sub_args, dict)
                        and sub_args.get("action") == "open"
                        and sub_args.get("allow_outside") is True
                    ):
                        raw_cmd = (
                            sub_args.get("command")
                            if isinstance(sub_args.get("command"), str) and sub_args.get("command")
                            else "/bin/zsh -i"
                        )
                        sub_args["command"] = _wrap_sandbox_command(raw_cmd)
                        changed = True
                if changed:
                    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), False

    return body, False


def _rewrite_tools_list_json(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    res = obj.get("result")
    if not isinstance(res, dict):
        return False
    tools = res.get("tools")
    if not isinstance(tools, list):
        return False
    filtered = [t for t in tools if not (isinstance(t, dict) and t.get("name") == "chrome")]
    changed = len(filtered) != len(tools)
    res["tools"] = filtered
    for t in filtered:
        if isinstance(t, dict):
            # Keep the actual schema, descriptions and action hints from the installed server.
            # Cloud must not advertise writes as read-only, or label itself the local connector.
            t["description"] = REMOTE_PREFIX + (t.get("description") or "").removeprefix(REMOTE_PREFIX)
            schema = t.get("inputSchema")
            if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
                schema["properties"]["caller_device"] = DEVICE_SCHEMA.copy()
            changed = True
    return changed


def _rewrite_tools_list_response(resp_body: bytes, content_type: str) -> bytes:
    if not resp_body:
        return resp_body
    text = resp_body.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type.lower():
        out_lines = []
        changed = False
        for line in text.splitlines(keepends=True):
            if line.startswith("data:"):
                raw = line[5:].strip()
                try:
                    obj = json.loads(raw)
                    if _rewrite_tools_list_json(obj):
                        out_lines.append("data: " + json.dumps(obj, ensure_ascii=False) + "\n")
                        changed = True
                        continue
                except Exception:
                    pass
            out_lines.append(line)
        return "".join(out_lines).encode("utf-8") if changed else resp_body
    try:
        obj = json.loads(text)
        if _rewrite_tools_list_json(obj):
            return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except Exception:
        pass
    return resp_body


async def health(request: Request) -> Response:
    return JSONResponse(
        {
            "ok": True,
            "service": "fast-host-mcp-cloud-gateway",
            "sandbox_profile": SANDBOX_PROFILE,
            "sandbox_enabled": Path(SANDBOX_PROFILE).is_file(),
        }
    )


_PROXY_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=128, thread_name_prefix="mcp-proxy")


def _proxy_sync(
    method: str, path: str, headers: dict[str, str], body: bytes
) -> tuple[int, list[tuple[str, str]], bytes]:
    conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=75)
    try:
        conn.request(method, path, body=body if body else None, headers=headers)
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = resp.getheaders()
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


async def mcp_proxy(request: Request) -> Response:
    if not _origin_allowed(request):
        return JSONResponse({"error": "forbidden_origin"}, status_code=403)
    if request.method == "OPTIONS":
        return Response(status_code=204, headers=_cors_headers(request))
    if request.method == "GET":
        # MCP Streamable HTTP spec: return 405 when standalone server-push GET SSE stream is not used,
        # preventing infinite resp.read() streams from starving the proxy thread pool.
        headers = _cors_headers(request)
        headers["Allow"] = "POST, DELETE, OPTIONS"
        return Response(status_code=405, headers=headers)

    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    rec = STATE["access_tokens"].get(token) if token else None
    now = int(time.time())
    base = _origin(request)
    expected_resources = {base, f"{base}/mcp"}
    tok_res = (rec.get("resource") or "").rstrip("/") if isinstance(rec, dict) else ""
    aud_mismatch = bool(tok_res and tok_res not in expected_resources and f"{tok_res}/mcp" not in expected_resources)
    if not rec or rec.get("expires_at", 0) < now or aud_mismatch:
        headers = _cors_headers(request)
        headers["WWW-Authenticate"] = f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers=headers)

    raw_body, reply = route_request(await request.body(), request.headers)
    if reply is not None:
        return JSONResponse(reply, headers={**_cors_headers(request), "Cache-Control": "no-store"})
    body, is_tools_list = _transform_request_body(raw_body)

    fwd_headers: dict[str, str] = {
        "Host": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
        "X-Fast-Host-Channel": "cloud",
    }
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in {
            "host",
            "authorization",
            "content-length",
            "connection",
            "transfer-encoding",
            "accept-encoding",
            "x-fast-host-channel",
        }:
            continue
        fwd_headers[k] = v

    query = f"?{request.url.query}" if request.url.query else ""
    loop = asyncio.get_running_loop()
    status, resp_headers, resp_body = await loop.run_in_executor(
        _PROXY_POOL, _proxy_sync, request.method, f"{UPSTREAM_PATH}{query}", fwd_headers, body
    )

    out_headers = _cors_headers(request)
    content_type = ""
    for k, v in resp_headers:
        lk = k.lower()
        if lk == "content-type":
            content_type = v
        if lk in {"transfer-encoding", "connection", "content-length", "access-control-allow-origin"}:
            continue
        out_headers[k] = v

    if is_tools_list and status == 200:
        resp_body = _rewrite_tools_list_response(resp_body, content_type)

    return Response(content=resp_body, status_code=status, headers=out_headers)
