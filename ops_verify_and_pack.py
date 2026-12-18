#!/usr/bin/env python3
"""
ops_verify_and_pack.py — Automated pre-flight check, dual-channel MCP HTTP probe,
Live2D HUD asset integrity audit, desensitization, privacy regex audit, and
~/Desktop/fast-host-mcp-suite.zip builder.
"""

from __future__ import annotations

import ast
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

MCP_DIR = Path(__file__).resolve().parent
HUD_WEB_DIR = MCP_DIR / "hud_web"
SUITE_ZIP = Path.home() / "Desktop/fast-host-mcp-suite.zip"
EXPECTED_TOOLS = {"sh", "py", "fs", "cua", "ego", "gui", "bg", "sys_info", "pty_term", "batch"}
_DEFAULT_PRIVACY_PATTERN = (
    r"(?i)(/Users/(?!<your-username>/)[A-Za-z0-9._-]+/|fh_at_[A-Za-z0-9_-]{8,}|fh_rt_[A-Za-z0-9_-]{8,})"
)
_EXTRA_PRIVACY = os.environ.get("FAST_HOST_PRIVACY_EXTRA_RE", "").strip()
PRIVACY_FORBIDDEN_RE = re.compile(
    f"{_DEFAULT_PRIVACY_PATTERN}|(?:{_EXTRA_PRIVACY})" if _EXTRA_PRIVACY else _DEFAULT_PRIVACY_PATTERN
)
BINARY_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".moc3", ".woff", ".woff2"}


def _http_req(
    port: int, method: str, path: str, headers: dict[str, str] | None = None, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        hdrs = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
            hdrs.setdefault("Accept", "application/json, text/event-stream")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        out_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, out_hdrs, raw
    finally:
        conn.close()


def _parse_rpc(raw: str) -> dict[str, Any]:
    try:
        return json.loads(raw)
    except Exception:
        for ln in raw.splitlines():
            if ln.startswith("data:"):
                try:
                    return json.loads(ln[5:].strip())
                except Exception:
                    pass
    return {}


def _module_sources() -> list[Path]:
    return [p for folder in ("core", "tools", "gateway") for p in sorted((MCP_DIR / folder).glob("*.py"))]


def _check_inline_scripts(page: Path) -> None:
    html = page.read_text(encoding="utf-8").replace("__CSRF_JSON__", '"test"')
    scripts = [js for js in re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.S) if js.strip()]
    if not scripts:
        raise RuntimeError(f"No inline script in {page}")
    for js in scripts:
        result = subprocess.run(["node", "--check"], input=js, text=True, capture_output=True)
        if result.returncode:
            raise RuntimeError(f"{page}: {result.stderr}")


def verify_syntax_and_hud_assets() -> dict[str, Any]:
    checked = []
    for fp in (MCP_DIR / "server.py", MCP_DIR / "cloud_gateway.py", *_module_sources()):
        name = str(fp.relative_to(MCP_DIR))
        src = fp.read_text(encoding="utf-8")
        ast.parse(src, filename=str(fp))
        compile(src, str(fp), "exec")
        checked.append({"file": name, "lines": len(src.splitlines()), "bytes": len(src.encode("utf-8"))})

    pixi_fp = HUD_WEB_DIR / "vendor" / "pixi.min.js"
    idx_fp = HUD_WEB_DIR / "index.html"
    if not pixi_fp.is_file() or pixi_fp.stat().st_size < 100_000:
        raise RuntimeError(f"Missing or corrupted offline PixiJS WebGL runtime: {pixi_fp}")
    if not idx_fp.is_file() or idx_fp.stat().st_size < 20_000:
        raise RuntimeError(f"Missing or truncated HUD WebGL stage HTML: {idx_fp}")

    _check_inline_scripts(MCP_DIR / "gateway/dashboard.html")
    _check_inline_scripts(idx_fp)
    hakimi_layers = (
        "chibi_idle.png",
        "chibi_blink.png",
        "chibi_happy.png",
        "chibi_hiss.png",
        "chibi_coding.png",
        "gemini_star.png",
    )
    rig_dir = HUD_WEB_DIR / "hakimi_rig"
    layers_verified = {}
    for lname in hakimi_layers:
        lfp = rig_dir / lname
        if not lfp.is_file() or lfp.stat().st_size < 1_000:
            raise RuntimeError(f"Missing or empty Hakimi Live2D layer: {lfp}")
        with lfp.open("rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                raise RuntimeError(f"Invalid PNG header in Hakimi layer: {lfp}")
        layers_verified[lname] = lfp.stat().st_size

    return {"ok": True, "checked": checked, "hakimi_rig_layers_verified": len(layers_verified)}


def probe_services() -> dict[str, Any]:
    checks: dict[str, Any] = {}

    st, _, raw = _http_req(8789, "GET", "/health")
    h_obj = json.loads(raw) if st == 200 else {}
    checks["gateway_health_200"] = st == 200 and h_obj.get("ok") is True

    st_get, hdr_get, _ = _http_req(8789, "GET", "/mcp")
    checks["gateway_get_mcp_405"] = st_get == 405 and "POST" in hdr_get.get("allow", "")

    st_dash_loc, _, raw_dash = _http_req(8789, "GET", "/dashboard", headers={"Host": "127.0.0.1:8789"})
    checks["dashboard_local_200"] = st_dash_loc == 200 and "本机双栏协同控制台" in raw_dash

    st_dash_funnel, _, _ = _http_req(
        8789,
        "GET",
        "/dashboard",
        headers={"Host": "127.0.0.1:8789", "X-Forwarded-For": "203.0.113.9"},
    )
    checks["dashboard_funnel_blocked_403"] = st_dash_funnel == 403

    st_dash_api, _, raw_dash_api = _http_req(8789, "GET", "/dashboard/api/state", headers={"Host": "127.0.0.1:8789"})
    checks["dashboard_state_api_200"] = st_dash_api == 200 and json.loads(raw_dash_api).get("ok") is True

    st_hud_api, _, raw_hud_api = _http_req(8789, "GET", "/dashboard/api/hud", headers={"Host": "127.0.0.1:8789"})
    hud_obj = json.loads(raw_hud_api) if st_hud_api == 200 else {}
    checks["hud_api_200"] = st_hud_api == 200 and hud_obj.get("ok") is True
    checks["hud_companion_enriched"] = isinstance(hud_obj.get("companion"), dict) and bool(
        hud_obj["companion"].get("mood")
    )

    st_hud_app, _, raw_hud_app = _http_req(
        8789, "GET", "/dashboard/hud-app/index.html", headers={"Host": "127.0.0.1:8789"}
    )
    checks["hud_web_app_local_200"] = st_hud_app == 200 and "Hakimi Thought Companion" in raw_hud_app

    st_pixi, _, _ = _http_req(8789, "GET", "/dashboard/hud-app/vendor/pixi.min.js", headers={"Host": "127.0.0.1:8789"})
    st_h_idle, _, _ = _http_req(
        8789, "GET", "/dashboard/hud-app/hakimi_rig/chibi_idle.png", headers={"Host": "127.0.0.1:8789"}
    )
    st_h_hiss, _, _ = _http_req(
        8789, "GET", "/dashboard/hud-app/hakimi_rig/chibi_hiss.png", headers={"Host": "127.0.0.1:8789"}
    )
    st_h_code, _, _ = _http_req(
        8789, "GET", "/dashboard/hud-app/hakimi_rig/chibi_coding.png", headers={"Host": "127.0.0.1:8789"}
    )
    st_h_star, _, _ = _http_req(
        8789, "GET", "/dashboard/hud-app/hakimi_rig/gemini_star.png", headers={"Host": "127.0.0.1:8789"}
    )
    checks["hud_web_hakimi_rig_200"] = (
        st_pixi == 200 and st_h_idle == 200 and st_h_hiss == 200 and st_h_code == 200 and st_h_star == 200
    )

    st_hud_web_funnel, _, _ = _http_req(
        8789,
        "GET",
        "/dashboard/hud-app/index.html",
        headers={"Host": "127.0.0.1:8789", "X-Forwarded-For": "203.0.113.9"},
    )
    checks["hud_web_funnel_blocked_403"] = st_hud_web_funnel == 403

    st_hud_csrf, _, _ = _http_req(
        8789,
        "POST",
        "/dashboard/api/hud_stop",
        headers={"Host": "127.0.0.1:8789", "Origin": "http://127.0.0.1:3000"},
        body={"name": "x"},
    )
    checks["hud_browser_origin_blocked_403"] = st_hud_csrf == 403

    st_evil, _, _ = _http_req(
        8789,
        "POST",
        "/mcp",
        headers={"Origin": "https://evil.example"},
        body={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    checks["gateway_evil_origin_403"] = st_evil == 403

    st_unauth, hdr_unauth, _ = _http_req(
        8789,
        "POST",
        "/mcp",
        body={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    checks["gateway_unauth_401"] = st_unauth == 401 and "resource_metadata=" in hdr_unauth.get("www-authenticate", "")

    st_loc, _, raw_loc = _http_req(
        8788,
        "POST",
        "/mcp",
        headers={"Host": "127.0.0.1:8788"},
        body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    loc_tools = {t["name"] for t in (_parse_rpc(raw_loc).get("result") or {}).get("tools", [])}
    checks["local_8788_tools_10"] = st_loc == 200 and loc_tools == EXPECTED_TOOLS

    state_file = MCP_DIR / ".oauth_state.json"
    if state_file.is_file():
        st_data = json.loads(state_file.read_text(encoding="utf-8"))
        now = __import__("time").time()
        valid_tok = next(
            (
                tok
                for tok, rec in (st_data.get("access_tokens") or {}).items()
                if isinstance(rec, dict) and rec.get("expires_at", 0) > now + 60 and not rec.get("resource")
            ),
            None,
        )
        if valid_tok:
            st_cld, _, raw_cld = _http_req(
                8789,
                "POST",
                "/mcp",
                headers={"Authorization": f"Bearer {valid_tok}"},
                body={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            )
            cld_tools = {t["name"] for t in (_parse_rpc(raw_cld).get("result") or {}).get("tools", [])}
            checks["cloud_8789_tools_10"] = st_cld == 200 and cld_tools == EXPECTED_TOOLS

    all_ok = all(bool(v) for v in checks.values())
    if not all_ok:
        raise RuntimeError(f"Service probe failed: {checks}")
    return checks


def _portable_module(fp: Path) -> bytes:
    src = fp.read_text(encoding="utf-8")
    if fp.name == "runtime.py":
        src = src.replace(
            'str(Path.home() / ".local/bin/cua-driver")',
            '(str(Path.home() / ".local/bin/cua-driver") if (Path.home() / ".local/bin/cua-driver").is_file() else "/Applications/CuaDriver.app/Contents/MacOS/cua-driver")',
        )
    compile(src, str(fp), "exec")
    return src.encode("utf-8")


def _desensitize_sandbox_sb(src: str) -> str:
    return re.sub(r"/Users/[A-Za-z0-9._-]+/", "/Users/<your-username>/", src)


def _upgrade_install_sh(src: str) -> str:
    out = src
    anchor = 'cp "$SRC_DIR/cloud_gateway.py" "$DEST_DIR/cloud_gateway.py"'
    if "for module in core tools gateway" not in out:
        if anchor not in out:
            raise RuntimeError("Unrecognized installer: missing gateway install step")
        out = out.replace(
            anchor,
            anchor
            + """
for module in core tools gateway; do
  mkdir -p "$DEST_DIR/$module"
  cp -R "$SRC_DIR/$module/." "$DEST_DIR/$module/"
done
cp "$SRC_DIR/pyproject.toml" "$SRC_DIR/uv.lock" "$SRC_DIR/sync_gemini_local_mcp.py" "$DEST_DIR/" """.rstrip(),
        )
    out = out.replace('"mcp[cli]"', '"mcp[cli]==2.3.0"')
    if "hud_web" not in out:
        out = out.replace(
            'cp "$SRC_DIR/thought_hud.swift" "$DEST_DIR/thought_hud.swift"',
            'cp "$SRC_DIR/thought_hud.swift" "$DEST_DIR/thought_hud.swift"\nrm -rf "$DEST_DIR/hud_web"\ncp -R "$SRC_DIR/hud_web" "$DEST_DIR/hud_web"',
        )
    out = out.replace(
        'swiftc -O "$DEST_DIR/thought_hud.swift" -o "$HOME/.local/bin/fast-thought-hud"',
        'swiftc -O -framework Cocoa -framework WebKit "$DEST_DIR/thought_hud.swift" -o "$HOME/.local/bin/fast-thought-hud"',
    )
    if "com.fast-thought-hud.plist" not in out:
        hud_plist_block = """cat > "$HOME/Library/LaunchAgents/com.fast-thought-hud.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.fast-thought-hud</string>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>ProgramArguments</key>
  <array>
    <string>$HOME/.local/bin/fast-thought-hud</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/fast-thought-hud.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/fast-thought-hud.err.log</string>
</dict>
</plist>
EOF

"""
        out = out.replace("UID_NUM=$(id -u)", hud_plist_block + "UID_NUM=$(id -u)")
        out = out.replace(
            'launchctl bootstrap "gui/$UID_NUM" "$HOME/Library/LaunchAgents/com.fast-host-mcp-gateway.plist"',
            'launchctl bootstrap "gui/$UID_NUM" "$HOME/Library/LaunchAgents/com.fast-host-mcp-gateway.plist"\nlaunchctl bootout "gui/$UID_NUM" "$HOME/Library/LaunchAgents/com.fast-thought-hud.plist" 2>/dev/null || true\nlaunchctl bootstrap "gui/$UID_NUM" "$HOME/Library/LaunchAgents/com.fast-thought-hud.plist"',
        )
    return out


def build_portable_zip() -> dict[str, Any]:
    if not SUITE_ZIP.is_file():
        raise FileNotFoundError(f"Existing suite template zip not found at {SUITE_ZIP}")

    preserved: dict[str, bytes] = {}
    keep_entries = (
        "fast-host-mcp-suite/README_给Gemini的一键安装提示词.md",
        "fast-host-mcp-suite/fast-host-mcp/install.sh",
        "fast-host-mcp-suite/skills/ego-browser/SKILL.md",
        "fast-host-mcp-suite/skills/proactive-tool-subagent-execution/SKILL.md",
    )
    with zipfile.ZipFile(SUITE_ZIP, "r") as zf:
        for k in keep_entries:
            preserved[k] = zf.read(k)

    sb_clean = _desensitize_sandbox_sb((MCP_DIR / "workspace_sandbox.sb").read_text(encoding="utf-8"))
    ocr_clean = (MCP_DIR / "vision_ocr.swift").read_text(encoding="utf-8")
    hud_clean = (MCP_DIR / "thought_hud.swift").read_text(encoding="utf-8")
    install_clean = _upgrade_install_sh(preserved["fast-host-mcp-suite/fast-host-mcp/install.sh"].decode("utf-8"))

    entries: dict[str, bytes] = {
        "fast-host-mcp-suite/README_给Gemini的一键安装提示词.md": preserved[
            "fast-host-mcp-suite/README_给Gemini的一键安装提示词.md"
        ],
        "fast-host-mcp-suite/fast-host-mcp/cloud_gateway.py": _portable_module(MCP_DIR / "cloud_gateway.py"),
        "fast-host-mcp-suite/fast-host-mcp/install.sh": install_clean.encode("utf-8"),
        "fast-host-mcp-suite/fast-host-mcp/server.py": _portable_module(MCP_DIR / "server.py"),
        "fast-host-mcp-suite/fast-host-mcp/vision_ocr.swift": ocr_clean.encode("utf-8"),
        "fast-host-mcp-suite/fast-host-mcp/thought_hud.swift": hud_clean.encode("utf-8"),
        "fast-host-mcp-suite/fast-host-mcp/workspace_sandbox.sb": sb_clean.encode("utf-8"),
        "fast-host-mcp-suite/fast-host-mcp/sync_gemini_local_mcp.py": (
            MCP_DIR / "sync_gemini_local_mcp.py"
        ).read_bytes(),
        "fast-host-mcp-suite/skills/ego-browser/SKILL.md": preserved["fast-host-mcp-suite/skills/ego-browser/SKILL.md"],
        "fast-host-mcp-suite/skills/proactive-tool-subagent-execution/SKILL.md": (
            (MCP_DIR / "skills/proactive-tool-subagent-execution/SKILL.md").read_bytes()
            if (MCP_DIR / "skills/proactive-tool-subagent-execution/SKILL.md").is_file()
            else preserved["fast-host-mcp-suite/skills/proactive-tool-subagent-execution/SKILL.md"]
        ),
    }

    base = "fast-host-mcp-suite/fast-host-mcp"
    for fp in _module_sources():
        entries[f"{base}/{fp.relative_to(MCP_DIR)}"] = _portable_module(fp)
    for name in ("gateway/dashboard.html", "pyproject.toml", "uv.lock"):
        entries[f"{base}/{name}"] = (MCP_DIR / name).read_bytes()

    # Bundle offline Live2D HUD Web App + active v10 Q-version Hakimi rig PNGs (skip unused legacy layers)
    active_rig_pngs = {
        "chibi_idle.png", "chibi_blink.png", "chibi_happy.png",
        "chibi_hiss.png", "chibi_coding.png", "gemini_star.png",
    }
    for asset_fp in sorted(HUD_WEB_DIR.rglob("*")):
        if asset_fp.is_file() and asset_fp.name != ".DS_Store":
            rel_arc = asset_fp.relative_to(HUD_WEB_DIR).as_posix()
            if rel_arc.startswith("hakimi_rig/") and asset_fp.name not in active_rig_pngs:
                continue
            entries[f"fast-host-mcp-suite/fast-host-mcp/hud_web/{rel_arc}"] = asset_fp.read_bytes()

    # Strict zero-privacy-leak scan across all paths & all text/code/config files
    leaks: list[str] = []
    for arcname, raw_bytes in entries.items():
        if ".oauth_state" in arcname and not arcname.endswith((".py", ".sb", ".md", ".sh")):
            leaks.append(f"Forbidden secret file entry: {arcname}")
        for pm in PRIVACY_FORBIDDEN_RE.finditer(arcname):
            leaks.append(f"Archive path {arcname} matched '{pm.group(0)}'")
        ext = Path(arcname).suffix.lower()
        if ext in BINARY_EXTS:
            continue
        txt = raw_bytes.decode("utf-8", errors="replace")
        for m in PRIVACY_FORBIDDEN_RE.finditer(txt):
            ln_no = txt.count("\n", 0, m.start()) + 1
            leaks.append(f"{arcname}:{ln_no} matched '{m.group(0)}'")
    if leaks:
        raise RuntimeError(f"PRIVACY SCAN FAILED! Refusing to build zip: {leaks}")

    tmp_zip = SUITE_ZIP.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for arcname, raw_bytes in entries.items():
            zout.writestr(arcname, raw_bytes)
    os.replace(tmp_zip, SUITE_ZIP)

    sha256_hex = hashlib.sha256(SUITE_ZIP.read_bytes()).hexdigest()
    return {
        "zip_path": str(SUITE_ZIP),
        "zip_bytes": SUITE_ZIP.stat().st_size,
        "zip_mb": round(SUITE_ZIP.stat().st_size / 1048576, 2),
        "sha256": sha256_hex,
        "files_count": len(entries),
        "privacy_scan": "CLEAN (0 sensitive matches)",
    }


def main() -> int:
    report = {
        "syntax": verify_syntax_and_hud_assets(),
        "probes": probe_services(),
        "package": build_portable_zip(),
    }
    print(json.dumps({"ok": True, **report}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
