"""Loopback dashboard, HUD backend, and optional OAuth Cloud MCP gateway."""

from __future__ import annotations

import os as _boot_os
import sys as _boot_sys
import tempfile as _boot_tmp
from pathlib import Path as _BootPath

if _boot_os.name == "nt":
    _repo_boot = str(_BootPath(__file__).resolve().parent)
    if _repo_boot not in _boot_sys.path:
        _boot_sys.path.insert(0, _repo_boot)
    import site as _boot_site

    _venv_sp = _BootPath(__file__).resolve().parent / ".venv" / "Lib" / "site-packages"
    if _venv_sp.is_dir():
        _boot_site.addsitedir(str(_venv_sp))
    if (
        _boot_sys.stdout is None
        or _boot_sys.stderr is None
        or _boot_sys.__stdout__ is None
        or _boot_sys.__stderr__ is None
    ):
        _rdir = _BootPath(_boot_os.environ.get("FAST_HOST_RUNTIME_DIR", _boot_tmp.gettempdir()))
        _rdir.mkdir(parents=True, exist_ok=True)
        _boot_fh = open(_rdir / "fast-host-mcp-gateway.err.log", "a", encoding="utf-8", buffering=1)
        _boot_sys.stdout = _boot_sys.__stdout__ = _boot_fh
        _boot_sys.stderr = _boot_sys.__stderr__ = _boot_fh

import argparse
import json
import os
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from gateway.dashboard import (
    dashboard_api_action,
    dashboard_api_hud,
    dashboard_api_hud_stop,
    dashboard_api_state,
    dashboard_hud_static,
    dashboard_page,
)
from gateway.oauth import (
    auth_server_metadata,
    ensure_oauth_state,
    oauth_authorize,
    oauth_register,
    oauth_revoke,
    oauth_token,
    protected_resource_metadata,
)
from core.runtime import RUNTIME_ROOT
from gateway.proxy import health, mcp_proxy


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"", "0", "false", "no", "off"}


def create_app(*, enable_cloud_mcp: bool | None = None) -> Starlette:
    cloud_enabled = _env_flag("FAST_HOST_ENABLE_CLOUD_MCP", True) if enable_cloud_mcp is None else enable_cloud_mcp

    async def gateway_health(request: Request) -> Response:
        base_resp = await health(request)
        data = json.loads(base_resp.body)
        data["cloud_mcp_enabled"] = cloud_enabled
        data["mode"] = "cloud_enabled" if cloud_enabled else "local_only"
        return JSONResponse(data)

    routes = [
        Route("/health", gateway_health, methods=["GET"]),
        Route("/dashboard", dashboard_page, methods=["GET"]),
        Route("/dashboard/api/state", dashboard_api_state, methods=["GET"]),
        Route("/dashboard/hud-app", dashboard_hud_static, methods=["GET", "HEAD"]),
        Route("/dashboard/hud-app/{rel_path:path}", dashboard_hud_static, methods=["GET", "HEAD"]),
        Route("/dashboard/api/hud", dashboard_api_hud, methods=["GET"]),
        Route("/dashboard/api/hud_stop", dashboard_api_hud_stop, methods=["POST"]),
        Route("/dashboard/api/action", dashboard_api_action, methods=["POST"]),
    ]
    if cloud_enabled:
        routes.extend(
            [
                Route("/.well-known/oauth-protected-resource", protected_resource_metadata, methods=["GET", "OPTIONS"]),
                Route(
                    "/.well-known/oauth-protected-resource/mcp",
                    protected_resource_metadata,
                    methods=["GET", "OPTIONS"],
                ),
                Route("/.well-known/oauth-authorization-server", auth_server_metadata, methods=["GET", "OPTIONS"]),
                Route("/.well-known/openid-configuration", auth_server_metadata, methods=["GET", "OPTIONS"]),
                Route("/oauth/register", oauth_register, methods=["POST", "OPTIONS"]),
                Route("/oauth/authorize", oauth_authorize, methods=["GET", "POST"]),
                Route("/oauth/token", oauth_token, methods=["POST", "OPTIONS"]),
                Route("/oauth/revoke", oauth_revoke, methods=["POST", "OPTIONS"]),
                Route("/mcp", mcp_proxy, methods=["GET", "POST", "DELETE", "OPTIONS"]),
            ]
        )
    return Starlette(routes=routes)


app = create_app()


def _trim_gw_err_log() -> None:
    lp = RUNTIME_ROOT / "fast-host-mcp-gateway.err.log"
    try:
        if lp.is_file() and lp.stat().st_size > 256_000:
            with open(lp, "rb+") as fh:
                fh.seek(-32_000, os.SEEK_END)
                tail = fh.read()
                fh.seek(0)
                fh.write(b"[... auto-trimmed gateway log ...]\n" + tail)
                fh.truncate()
    except Exception:
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description="fast-host-mcp local dashboard & optional cloud MCP gateway")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8789)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--local-only",
        action="store_true",
        help="Serve only loopback /dashboard, /health, and HUD endpoints (disable /mcp and /oauth/*)",
    )
    mode.add_argument(
        "--enable-cloud-mcp",
        action="store_true",
        help="Enable optional OAuth 2.1 remote Cloud MCP gateway routes (/mcp, /oauth/*)",
    )
    args = ap.parse_args()

    if args.local_only:
        cloud_enabled = False
    elif args.enable_cloud_mcp:
        cloud_enabled = True
    else:
        cloud_enabled = _env_flag("FAST_HOST_ENABLE_CLOUD_MCP", True)

    if cloud_enabled:
        ensure_oauth_state()

    _trim_gw_err_log()
    uvicorn.run(create_app(enable_cloud_mcp=cloud_enabled), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
