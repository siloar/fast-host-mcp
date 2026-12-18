"""OAuth metadata, authorization flow and gateway state."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from core.connectors import CLOUD_NAME

STATE_FILE = Path(__file__).resolve().parents[1] / ".oauth_state.json"


ACCESS_TOKEN_TTL = 30 * 24 * 3600  # 30 days
CODE_TTL = 300  # 5 minutes


def _load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    state = {
        "owner_passphrase": secrets.token_urlsafe(12),
        "static_client_id": "fast-host-mcp-client",
        "static_client_secret": secrets.token_urlsafe(24),
        "clients": {},
        "codes": {},
        "access_tokens": {},
        "refresh_tokens": {},
    }
    state["clients"][state["static_client_id"]] = {
        "client_id": state["static_client_id"],
        "client_secret": state["static_client_secret"],
        "client_name": "Fast Host MCP (Static)",
        "redirect_uris": [
            "https://oauth-redirect.googleusercontent.com/r/",
            "https://oauth-redirect-sandbox.googleusercontent.com/r/",
            "https://oauth-redirect-test.googleusercontent.com/r/",
            "https://oauth-redirect.googleusercontent.com/a/",
            "https://oauth-redirect-sandbox.googleusercontent.com/a/",
            "https://oauth-redirect-test.googleusercontent.com/a/",
            "https://gemini.google.com/oauth-redirect",
        ],
        "token_endpoint_auth_method": "client_secret_post",
    }
    return state


def ensure_oauth_state() -> None:
    """Persist initial OAuth credentials only when Cloud MCP is actually enabled."""
    if not STATE_FILE.exists():
        _save_state(STATE)


def _prune_state(state: dict[str, Any]) -> bool:
    now = int(time.time())
    changed = False
    codes = state.get("codes") or {}
    exp_codes = [k for k, v in codes.items() if not isinstance(v, dict) or v.get("expires_at", 0) < now]
    for k in exp_codes:
        codes.pop(k, None)
        changed = True

    atokens = state.get("access_tokens") or {}
    exp_at = [k for k, v in atokens.items() if not isinstance(v, dict) or v.get("expires_at", 0) < now]
    for k in exp_at:
        atokens.pop(k, None)
        changed = True

    rtokens = state.get("refresh_tokens") or {}
    exp_rt = [k for k, v in rtokens.items() if not isinstance(v, dict) or v.get("created_at", now) < now - 180 * 86400]
    for k in exp_rt:
        rtokens.pop(k, None)
        changed = True

    active_cids = {state.get("static_client_id", "fast-host-mcp-client")}
    for bucket in (codes, atokens, rtokens):
        for rec in bucket.values():
            if isinstance(rec, dict) and rec.get("client_id"):
                active_cids.add(rec["client_id"])
    clients = state.get("clients") or {}
    inactive_dyn = sorted(
        [
            (int(v.get("client_id_issued_at", 0)) if isinstance(v, dict) else 0, cid)
            for cid, v in clients.items()
            if cid not in active_cids and str(cid).startswith("dyn_")
        ]
    )
    for _, cid in inactive_dyn[:-50]:
        clients.pop(cid, None)
        changed = True
    return changed


def _save_state(state: dict[str, Any]) -> None:
    _prune_state(state)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, STATE_FILE)


STATE = _load_state()
if _prune_state(STATE) and STATE_FILE.exists():
    _save_state(STATE)


def _origin(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "127.0.0.1:8789"
    if "," in proto:
        proto = proto.split(",")[0].strip()
    if "," in host:
        host = host.split(",")[0].strip()
    return f"{proto}://{host}".rstrip("/")


def _origin_allowed(request: Request) -> bool:
    raw_origin = (request.headers.get("origin") or "").strip()
    if not raw_origin:
        return True
    parsed = urlparse(raw_origin)
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in {"127.0.0.1", "localhost", "::1"}:
        return True
    req_host = urlparse(_origin(request)).hostname or ""
    if req_host and host == req_host.lower():
        return True
    if host.endswith((".google.com", ".googleusercontent.com", ".ts.net")) or host in {"google.com"}:
        return True
    return False


def _cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin", "")
    allow_origin = origin if (origin and _origin_allowed(request)) else "https://gemini.google.com"
    return {
        "Access-Control-Allow-Origin": allow_origin,
        "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Mcp-Method, Mcp-Name",
        "Access-Control-Expose-Headers": "Mcp-Session-Id, WWW-Authenticate",
    }


def _b64url_sha256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _redirect_allowed(client: dict[str, Any], redirect_uri: str) -> bool:
    if not redirect_uri:
        return False
    allowed = client.get("redirect_uris") or []
    for u in allowed:
        if redirect_uri == u or (u.endswith("/") and redirect_uri.startswith(u)):
            return True
    parsed = urlparse(redirect_uri)
    if parsed.scheme == "https" and parsed.hostname in {
        "oauth-redirect.googleusercontent.com",
        "oauth-redirect-sandbox.googleusercontent.com",
        "oauth-redirect-test.googleusercontent.com",
        "gemini.google.com",
    }:
        return True
    return False


async def protected_resource_metadata(request: Request) -> Response:
    base = _origin(request)
    return JSONResponse(
        {
            "resource": f"{base}/mcp",
            "resource_name": CLOUD_NAME,
            "authorization_servers": [base],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
        },
        headers=_cors_headers(request),
    )


async def auth_server_metadata(request: Request) -> Response:
    base = _origin(request)
    return JSONResponse(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": ["mcp"],
        },
        headers=_cors_headers(request),
    )


async def oauth_register(request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)

    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)

    auth_method = body.get("token_endpoint_auth_method") or "none"
    client_id = f"dyn_{secrets.token_urlsafe(16)}"
    client_secret = "" if auth_method == "none" else secrets.token_urlsafe(24)
    now = int(time.time())

    record: dict[str, Any] = {
        "client_id": client_id,
        "client_name": str(body.get("client_name") or "MCP Client"),
        "redirect_uris": redirect_uris,
        "grant_types": body.get("grant_types") or ["authorization_code", "refresh_token"],
        "response_types": body.get("response_types") or ["code"],
        "token_endpoint_auth_method": auth_method,
        "client_id_issued_at": now,
    }
    if client_secret:
        record["client_secret"] = client_secret
        record["client_secret_expires_at"] = 0

    STATE["clients"][client_id] = record
    _save_state(STATE)
    return JSONResponse(record, status_code=201, headers=_cors_headers(request))


def _render_consent_page(params: dict[str, str], client_name: str, error: str = "") -> str:
    err_html = f'<div class="err">{html.escape(error)}</div>' if error else ""
    hidden_inputs = "\n".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">' for k, v in params.items()
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权 {CLOUD_NAME}</title>
<style>
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,sans-serif; background:#0b1020; color:#e6edf7; display:flex; align-items:center; justify-content:center; min-height:100vh; }}
  .card {{ width:min(440px,92vw); background:#131b31; border:1px solid #263459; border-radius:16px; padding:28px; box-shadow:0 20px 50px rgba(0,0,0,.45); }}
  h1 {{ margin:0 0 8px; font-size:20px; }}
  p {{ margin:0 0 16px; color:#9eb0d0; font-size:14px; line-height:1.5; }}
  .meta {{ background:#0d1426; border:1px solid #223055; border-radius:10px; padding:12px; font-size:13px; margin-bottom:16px; word-break:break-all; }}
  .meta b {{ color:#7dd3fc; }}
  label {{ display:block; font-size:13px; margin-bottom:6px; color:#cbd5e1; }}
  input[type=password] {{ width:100%; box-sizing:border-box; padding:11px 12px; border-radius:10px; border:1px solid #334673; background:#0b1020; color:#fff; font-size:15px; margin-bottom:16px; }}
  button {{ width:100%; padding:12px; border:0; border-radius:10px; background:#38bdf8; color:#08101f; font-weight:700; font-size:15px; cursor:pointer; }}
  button:hover {{ background:#7dd3fc; }}
  .err {{ background:#451a1a; border:1px solid #ef4444; color:#fecaca; padding:10px 12px; border-radius:8px; font-size:13px; margin-bottom:14px; }}
</style>
</head>
<body>
  <div class="card">
    <h1>授权 {CLOUD_NAME} 连接你的 Mac</h1>
    <p>客户端请求访问你本机 Mac 的沙盒化工作区 MCP 工具。请输入你的授权口令以批准连接。</p>
    <div class="meta">
      <div><b>客户端：</b>{html.escape(client_name)}</div>
      <div><b>回调地址：</b>{html.escape(params.get("redirect_uri", ""))}</div>
      <div><b>权限范围：</b>{html.escape(params.get("scope", "mcp") or "mcp")}</div>
    </div>
    {err_html}
    <form method="post" action="/oauth/authorize">
      {hidden_inputs}
      <label for="passphrase">本机授权口令</label>
      <input id="passphrase" name="passphrase" type="password" required autofocus placeholder="输入授权口令">
      <button type="submit">确认授权并连接</button>
    </form>
  </div>
</body>
</html>"""


async def oauth_authorize(request: Request) -> Response:
    if request.method == "GET":
        q = dict(request.query_params)
        client_id = q.get("client_id", "")
        redirect_uri = q.get("redirect_uri", "")
        client = STATE["clients"].get(client_id)
        if not client:
            return HTMLResponse("<h3>Unknown client_id</h3>", status_code=400)
        if not _redirect_allowed(client, redirect_uri):
            return HTMLResponse("<h3>Invalid redirect_uri</h3>", status_code=400)
        keep_keys = (
            "client_id",
            "redirect_uri",
            "response_type",
            "scope",
            "state",
            "code_challenge",
            "code_challenge_method",
            "resource",
        )
        params = {k: q.get(k, "") for k in keep_keys if q.get(k, "")}
        return HTMLResponse(_render_consent_page(params, client.get("client_name", client_id)))

    form = dict(await request.form())
    passphrase = str(form.get("passphrase", "")).strip()
    client_id = str(form.get("client_id", ""))
    redirect_uri = str(form.get("redirect_uri", ""))
    client = STATE["clients"].get(client_id)
    if not client or not _redirect_allowed(client, redirect_uri):
        return HTMLResponse("<h3>Invalid OAuth request</h3>", status_code=400)

    keep_keys = (
        "client_id",
        "redirect_uri",
        "response_type",
        "scope",
        "state",
        "code_challenge",
        "code_challenge_method",
        "resource",
    )
    params = {k: str(form.get(k, "")) for k in keep_keys if form.get(k)}

    if not secrets.compare_digest(passphrase, STATE["owner_passphrase"]):
        return HTMLResponse(
            _render_consent_page(params, client.get("client_name", client_id), error="口令不正确，请重试。"),
            status_code=403,
        )

    code = secrets.token_urlsafe(32)
    STATE["codes"][code] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": params.get("scope") or "mcp",
        "resource": params.get("resource", ""),
        "code_challenge": params.get("code_challenge", ""),
        "code_challenge_method": params.get("code_challenge_method", "S256"),
        "expires_at": int(time.time()) + CODE_TTL,
    }
    _save_state(STATE)

    parsed = urlparse(redirect_uri)
    qs = parse_qs(parsed.query)
    qs["code"] = [code]
    if params.get("state"):
        qs["state"] = [params["state"]]
    final_url = urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))
    return Response(status_code=302, headers={"Location": final_url})


async def oauth_token(request: Request) -> Response:
    ct = request.headers.get("content-type", "")
    data = await request.json() if "application/json" in ct else dict(await request.form())

    auth_hdr = request.headers.get("authorization", "")
    basic_cid = basic_csec = ""
    if auth_hdr.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
            basic_cid, basic_csec = decoded.split(":", 1)
        except Exception:
            pass

    grant_type = str(data.get("grant_type", ""))
    client_id = str(data.get("client_id") or basic_cid or "")
    client_secret = str(data.get("client_secret") or basic_csec or "")

    client = STATE["clients"].get(client_id)
    if client and client.get("client_secret"):
        if not secrets.compare_digest(client_secret, client["client_secret"]):
            return JSONResponse({"error": "invalid_client"}, status_code=401, headers=_cors_headers(request))

    now = int(time.time())

    if grant_type == "authorization_code":
        code = str(data.get("code", ""))
        rec = STATE["codes"].pop(code, None)
        if not rec or rec["expires_at"] < now:
            _save_state(STATE)
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "Invalid or expired code"},
                status_code=400,
                headers=_cors_headers(request),
            )
        if client_id and rec["client_id"] != client_id:
            _save_state(STATE)
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "client_id mismatch"},
                status_code=400,
                headers=_cors_headers(request),
            )
        if rec.get("code_challenge"):
            verifier = str(data.get("code_verifier", ""))
            if not verifier or not secrets.compare_digest(_b64url_sha256(verifier), rec["code_challenge"]):
                _save_state(STATE)
                return JSONResponse(
                    {"error": "invalid_grant", "error_description": "PKCE verification failed"},
                    status_code=400,
                    headers=_cors_headers(request),
                )

        access_token = f"fh_at_{secrets.token_urlsafe(32)}"
        refresh_token = f"fh_rt_{secrets.token_urlsafe(32)}"
        scope = rec.get("scope") or "mcp"
        res_aud = str(data.get("resource") or rec.get("resource") or "")
        STATE["access_tokens"][access_token] = {
            "client_id": rec["client_id"],
            "scope": scope,
            "resource": res_aud,
            "expires_at": now + ACCESS_TOKEN_TTL,
        }
        STATE["refresh_tokens"][refresh_token] = {
            "client_id": rec["client_id"],
            "scope": scope,
            "resource": res_aud,
            "created_at": now,
        }
        _save_state(STATE)
        return JSONResponse(
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": ACCESS_TOKEN_TTL,
                "refresh_token": refresh_token,
                "scope": scope,
            },
            headers=_cors_headers(request),
        )

    if grant_type == "refresh_token":
        rt = str(data.get("refresh_token", ""))
        rec = STATE["refresh_tokens"].get(rt)
        if not rec:
            return JSONResponse({"error": "invalid_grant"}, status_code=400, headers=_cors_headers(request))
        access_token = f"fh_at_{secrets.token_urlsafe(32)}"
        res_aud = str(data.get("resource") or rec.get("resource") or "")
        STATE["access_tokens"][access_token] = {
            "client_id": rec["client_id"],
            "scope": rec.get("scope") or "mcp",
            "resource": res_aud,
            "expires_at": now + ACCESS_TOKEN_TTL,
        }
        _save_state(STATE)
        return JSONResponse(
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": ACCESS_TOKEN_TTL,
                "refresh_token": rt,
                "scope": rec.get("scope") or "mcp",
            },
            headers=_cors_headers(request),
        )

    return JSONResponse({"error": "unsupported_grant_type"}, status_code=400, headers=_cors_headers(request))


async def oauth_revoke(request: Request) -> Response:
    ct = request.headers.get("content-type", "")
    data = await request.json() if "application/json" in ct else dict(await request.form())
    tok = str(data.get("token", ""))
    STATE["access_tokens"].pop(tok, None)
    STATE["refresh_tokens"].pop(tok, None)
    _save_state(STATE)
    return JSONResponse({"ok": True}, headers=_cors_headers(request))
