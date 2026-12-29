#!/usr/bin/env python3
"""
ops_verify_and_pack.py — Automated pre-flight check, dual-channel MCP HTTP probe,
desensitization, privacy regex audit, and ~/Desktop/fast-host-mcp-suite.zip builder.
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
from datetime import datetime
from pathlib import Path
from typing import Any

from core.tool_registry import get_expected_tool_names

MCP_DIR = Path(__file__).resolve().parent
SUITE_ZIP = Path.home() / "Desktop/fast-host-mcp-suite.zip"
EXPECTED_TOOLS = set(get_expected_tool_names())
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


def _skill_sources() -> list[Path]:
    skills_root = MCP_DIR / "skills"
    if not skills_root.is_dir():
        return []
    found: list[Path] = []
    for entry in sorted(skills_root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or not entry.is_dir() or entry.is_symlink():
            continue
        skill_md = entry / "SKILL.md"
        if skill_md.is_file() and not skill_md.is_symlink():
            found.append(skill_md)
    return found


def _check_inline_scripts(page: Path) -> None:
    html = page.read_text(encoding="utf-8").replace("__CSRF_JSON__", '"test"')
    scripts = [js for js in re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.S) if js.strip()]
    if not scripts:
        raise RuntimeError(f"No inline script in {page}")
    for js in scripts:
        result = subprocess.run(["node", "--check"], input=js, text=True, capture_output=True)
        if result.returncode:
            raise RuntimeError(f"{page}: {result.stderr}")


def verify_syntax_and_assets() -> dict[str, Any]:
    checked = []
    for fp in (MCP_DIR / "server.py", MCP_DIR / "cloud_gateway.py", *_module_sources()):
        name = str(fp.relative_to(MCP_DIR))
        src = fp.read_text(encoding="utf-8")
        ast.parse(src, filename=str(fp))
        compile(src, str(fp), "exec")
        checked.append({"file": name, "lines": len(src.splitlines()), "bytes": len(src.encode("utf-8"))})

    _check_inline_scripts(MCP_DIR / "gateway/dashboard.html")
    return {"ok": True, "checked": checked}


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
    checks["local_8788_tools_11"] = st_loc == 200 and loc_tools == EXPECTED_TOOLS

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
            checks["cloud_8789_tools_11"] = st_cld == 200 and cld_tools == EXPECTED_TOOLS

    all_ok = all(bool(v) for v in checks.values())
    if not all_ok:
        raise RuntimeError(f"Service probe failed: {checks}")
    return checks


def verify_sidebar_selftest() -> dict[str, Any]:
    bar_bin = MCP_DIR / "gemini_project_bar" / "GeminiProjectBar"
    if not bar_bin.is_file():
        return {"ran": False, "reason": "binary_not_found", "path": str(bar_bin)}
    result = subprocess.run([str(bar_bin), "--self-test"], text=True, capture_output=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(
            f"GeminiProjectBar --self-test failed (exit={result.returncode}): {result.stderr.strip() or result.stdout.strip()}"
        )
    return {"ran": True, "ok": True, "returncode": result.returncode}


def check_daemon_code_drift() -> list[dict[str, Any]]:
    source_files = [
        p
        for p in (MCP_DIR / "server.py", MCP_DIR / "cloud_gateway.py", *_module_sources())
        if p.is_file()
    ]
    if not source_files:
        return []
    newest_src = max(source_files, key=lambda p: p.stat().st_mtime)
    newest_dt = datetime.fromtimestamp(newest_src.stat().st_mtime)
    env = {**os.environ, "LC_ALL": "C"}
    drifts: list[dict[str, Any]] = []
    for port in (8788, 8789):
        lsof_res = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], text=True, capture_output=True, env=env)
        pids = sorted({ln.strip() for ln in lsof_res.stdout.splitlines() if ln.strip().isdigit()})
        for pid in pids:
            ps_res = subprocess.run(["ps", "-o", "lstart=", "-p", pid], text=True, capture_output=True, env=env)
            lstart_raw = ps_res.stdout.strip()
            if not lstart_raw:
                continue
            try:
                started_dt = datetime.strptime(lstart_raw, "%a %b %d %H:%M:%S %Y")
            except ValueError:
                continue
            if started_dt < newest_dt:
                rel_src = str(newest_src.relative_to(MCP_DIR))
                warn_msg = f"[WARN] stale daemon process on :{port} (pid={pid}) started at {started_dt.isoformat(sep=' ')} < {rel_src} mtime {newest_dt.isoformat(sep=' ')}"
                print(warn_msg, file=sys.stderr)
                drifts.append({"port": port, "pid": int(pid), "started_at": started_dt.isoformat(sep=" "), "newest_source": rel_src, "newest_mtime": newest_dt.isoformat(sep=" ")})
    return drifts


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
    return out


def build_portable_zip() -> dict[str, Any]:
    if not SUITE_ZIP.is_file():
        raise FileNotFoundError(f"Existing suite template zip not found at {SUITE_ZIP}")

    preserved: dict[str, bytes] = {}
    keep_entries = (
        "fast-host-mcp-suite/README_给Gemini的一键安装提示词.md",
        "fast-host-mcp-suite/fast-host-mcp/install.sh",
    )
    with zipfile.ZipFile(SUITE_ZIP, "r") as zf:
        for k in keep_entries:
            preserved[k] = zf.read(k)

    skill_sources = _skill_sources()
    if not skill_sources:
        raise RuntimeError(f"No repo skills/*/SKILL.md found under {MCP_DIR / 'skills'}")

    sb_clean = _desensitize_sandbox_sb((MCP_DIR / "workspace_sandbox.sb").read_text(encoding="utf-8"))
    ocr_clean = (MCP_DIR / "vision_ocr.swift").read_text(encoding="utf-8")
    install_clean = _upgrade_install_sh(preserved["fast-host-mcp-suite/fast-host-mcp/install.sh"].decode("utf-8"))

    entries: dict[str, bytes] = {
        "fast-host-mcp-suite/README_给Gemini的一键安装提示词.md": preserved[
            "fast-host-mcp-suite/README_给Gemini的一键安装提示词.md"
        ],
        "fast-host-mcp-suite/fast-host-mcp/cloud_gateway.py": _portable_module(MCP_DIR / "cloud_gateway.py"),
        "fast-host-mcp-suite/fast-host-mcp/install.sh": install_clean.encode("utf-8"),
        "fast-host-mcp-suite/fast-host-mcp/server.py": _portable_module(MCP_DIR / "server.py"),
        "fast-host-mcp-suite/fast-host-mcp/vision_ocr.swift": ocr_clean.encode("utf-8"),
        "fast-host-mcp-suite/fast-host-mcp/workspace_sandbox.sb": sb_clean.encode("utf-8"),
        "fast-host-mcp-suite/fast-host-mcp/sync_gemini_local_mcp.py": (
            MCP_DIR / "sync_gemini_local_mcp.py"
        ).read_bytes(),
    }
    for skill_md in skill_sources:
        rel_skill = skill_md.relative_to(MCP_DIR).as_posix()
        entries[f"fast-host-mcp-suite/{rel_skill}"] = skill_md.read_bytes()

    base = "fast-host-mcp-suite/fast-host-mcp"
    for fp in _module_sources():
        entries[f"{base}/{fp.relative_to(MCP_DIR)}"] = _portable_module(fp)
    for name in ("gateway/dashboard.html", "pyproject.toml", "uv.lock"):
        entries[f"{base}/{name}"] = (MCP_DIR / name).read_bytes()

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
        "packed_skills": [p.parent.name for p in skill_sources],
        "privacy_scan": "CLEAN (0 sensitive matches)",
    }


def main() -> int:
    report = {
        "syntax": verify_syntax_and_assets(),
        "sidebar_selftest": verify_sidebar_selftest(),
        "probes": probe_services(),
        "daemon_drift": check_daemon_code_drift(),
        "package": build_portable_zip(),
    }
    print(json.dumps({"ok": True, **report}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
