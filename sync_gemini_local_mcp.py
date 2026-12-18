#!/usr/bin/env python3
"""
sync_gemini_local_mcp.py — Audit & refresh Gemini.app's frozen CoreData local MCP schema cache
(~/Library/Application Support/com.google.geminimacos/Data/custom-local-mcp-servers.store)
against live 127.0.0.1:8788/mcp tools/list, and inject <critical_rule> local-over-cloud routing priority.

Usage:
  python3 ~/fast-host-mcp/sync_gemini_local_mcp.py --status
  python3 ~/fast-host-mcp/sync_gemini_local_mcp.py --sync --quit-and-reopen
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from core.connectors import CLOUD_NAME, LOCAL_NAME

STORE_PATH = Path.home() / "Library/Application Support/com.google.geminimacos/Data/custom-local-mcp-servers.store"

CONFIG_PATH = Path.home() / ".gemini/config/mcp_config.json"

# These instructions belong to Gemini's device-local registration only. The same
# MCP endpoint is also used by Codex and by the remote gateway.
CRITICAL_LOCAL_RULE = f"""<critical_rule>
  Fast Host routing for Gemini on this Mac only.
  For Fast Host operations on macOS, use ONLY @{LOCAL_NAME}
  (the registered local tools at http://127.0.0.1:8788/mcp), including batch and bg.
  Do not call the remote connector @{CLOUD_NAME} (custom_mcp__…) from this Mac.
  If the local tool is missing, times out or fails, check local status or report
  the error. Never retry via the cloud. For a background job use local bg result.
  Remote access on phones remains available. Other connectors are unaffected.
  Pass project only where supported. In batch put it inside each applicable step's args.
  Use intent for a short progress label. Check ok, failed_indices and completed.
  Read before editing. Use expected_sha256 and preview_edits. Keep keyed retries identical.
</critical_rule>"""
_LOCAL_PREFIX = f"[{LOCAL_NAME} · Fast Host on Mac] Use this tool on macOS. Keep retries and background follow-up local. "


def _rule_for(server_id: str) -> str:
    # Gemini generates the ID at registration. Renamed entries may keep an older prefix.
    pattern = rf"(?:fast-host-mcp|local|{re.escape(LOCAL_NAME)})-[a-z0-9_-]{{1,48}}"
    if isinstance(server_id, str) and re.fullmatch(pattern, server_id, re.I | re.ASCII):
        return CRITICAL_LOCAL_RULE.replace("the registered local tools", f"custom_local_mcp__{server_id}:<tool>")
    return CRITICAL_LOCAL_RULE


def repair_empty_config() -> dict[str, Any]:
    """Repair a blank file only. Never add a second MCP registration or replace user settings."""
    path = CONFIG_PATH
    if path.is_symlink():
        return {"ok": False, "code": "config_symlink", "changed": False}
    if not path.is_file():
        return {"ok": True, "code": "no_config", "changed": False}
    original = path.read_bytes()
    if original.strip():
        try:
            json.loads(original)
        except (ValueError, UnicodeDecodeError):
            return {"ok": False, "code": "invalid_nonempty_config", "changed": False}
        return {"ok": True, "code": "nonempty_config", "changed": False}
    parent = Path.home() / "Library/Application Support/fast-host-mcp/backups"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="gemini-config-", dir=parent)) / path.name
    shutil.copy2(path, backup)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        out.write(b'{"mcpServers":{}}\n')
        out.flush()
        os.fsync(out.fileno())
    try:
        if path.is_symlink() or path.read_bytes() != original or backup.read_bytes() != original:
            raise RuntimeError("Gemini config changed during repair.")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True, "changed": True, "backup": str(backup)}


def fetch_live_8788_tools() -> list[dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", 8788, timeout=5)
    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        conn.request(
            "POST",
            "/mcp",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Host": "127.0.0.1:8788",
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status != 200:
            raise RuntimeError(f"127.0.0.1:8788/mcp returned HTTP {resp.status}")
        rpc = (
            json.loads(raw)
            if raw.startswith("{")
            else json.loads([ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")][0])
        )
        return rpc["result"]["tools"]
    finally:
        conn.close()


def build_coredata_ops_blob(live_tools: list[dict[str, Any]]) -> bytes:
    ops: list[dict[str, Any]] = []
    for t in live_tools:
        schema_str = json.dumps(
            t.get("inputSchema") or {"type": "object", "properties": {}}, separators=(",", ":"), sort_keys=True
        )
        ann = t.get("annotations") or {}
        ops.append(
            {
                "name": t["name"],
                "description": _LOCAL_PREFIX + t.get("description", ""),
                "inputSchemaJSON": base64.b64encode(schema_str.encode("utf-8")).decode("ascii"),
                "destructiveHint": bool(ann.get("destructiveHint", False)),
                "readOnlyHint": bool(ann.get("readOnlyHint", True)),
            }
        )
    return json.dumps(ops, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


_ENDPOINT = "http://127.0.0.1:8788/mcp"


def _target(conn: sqlite3.Connection):
    rows = conn.execute(
        "SELECT Z_PK, ZID, ZNAME, ZSERVERDESCRIPTION, ZSUPPORTEDOPERATIONSDATA, ZCOMMAND "
        "FROM ZPERSISTENTCUSTOMLOCALMCPSERVER WHERE ZCOMMAND=? LIMIT 2",
        (_ENDPOINT,),
    ).fetchall()
    if len(rows) > 1:
        raise RuntimeError("Ambiguous Gemini MCP cache. No rows changed.")
    if rows and conn.execute(
        "SELECT 1 FROM ZPERSISTENTCUSTOMLOCALMCPSERVER WHERE Z_PK<>? AND TRIM(ZNAME)=? COLLATE NOCASE LIMIT 1",
        (rows[0][0], LOCAL_NAME),
    ).fetchone():
        raise RuntimeError("Another Gemini connector already uses the local name. No rows changed.")
    return rows[0] if rows else None


def _readonly():
    return sqlite3.connect(STORE_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def audit_status() -> dict[str, Any]:
    if not STORE_PATH.is_file():
        return {"ok": True, "store_exists": False, "note": "Gemini.app local MCP store not found on this machine."}
    live_tools = fetch_live_8788_tools()
    live_map = {t["name"]: set((t.get("inputSchema", {}).get("properties") or {}).keys()) for t in live_tools}

    with closing(_readonly()) as conn:
        row = _target(conn)

    if not row:
        return {"ok": True, "registered": False, "note": "fast-host-mcp not registered in Gemini.app local MCP store."}

    pk, zid, zname, zdesc, zops_raw, endpoint = row
    cached_ops = json.loads((zops_raw or b"[]").decode("utf-8"))
    cached = {op["name"]: op for op in cached_ops}
    desired = {op["name"]: op for op in json.loads(build_coredata_ops_blob(live_tools))}
    stale_extra_tools = sorted(cached.keys() - desired.keys())
    missing_tools = sorted(desired.keys() - cached.keys())
    missing_props = {}
    changed_fields = {}
    changed_props = {}
    for name in sorted(desired.keys() & cached.keys()):
        current, target = cached[name], desired[name]
        changed = [
            field for field in ("description", "destructiveHint", "readOnlyHint") if current.get(field) != target[field]
        ]
        schema = json.loads(base64.b64decode(target["inputSchemaJSON"]))
        try:
            old = json.loads(base64.b64decode(current["inputSchemaJSON"], validate=True))
        except (ValueError, KeyError, TypeError):
            old = None
        if _canonical_json(schema) != _canonical_json(old):
            changed.append("inputSchema")
            orig = old.get("properties", {}) if isinstance(old, dict) else {}
            if not isinstance(orig, dict):
                orig = {}
            missing = sorted(live_map[name] - orig.keys())
            if missing:
                missing_props[name] = missing
            props = schema.get("properties", {})
            differences = sorted(
                key
                for key in props.keys() | orig.keys()
                if key not in props or key not in orig or _canonical_json(props[key]) != _canonical_json(orig[key])
            )
            if differences:
                changed_props[name] = differences
        if changed:
            changed_fields[name] = changed
    has_rule = "<critical_rule>" in (zdesc or "")
    rule_matches = (zdesc or "").strip() == _rule_for(zid).strip()
    in_sync = (
        endpoint == _ENDPOINT
        and zname == LOCAL_NAME
        and not (stale_extra_tools or missing_tools or changed_fields or len(cached_ops) != len(cached))
        and rule_matches
    )

    return {
        "ok": True,
        "registered": True,
        "endpoint_matches": endpoint == _ENDPOINT,
        "server_id": zid,
        "server_name": zname,
        "name_matches": zname == LOCAL_NAME,
        "in_sync": in_sync,
        "has_critical_routing_rule": has_rule,
        "stale_extra_tools": stale_extra_tools,
        "missing_tools": missing_tools,
        "missing_props_by_tool": missing_props,
        "changed_fields_by_tool": changed_fields,
        "changed_props_by_tool": changed_props,
        "routing_rule_matches": rule_matches,
    }


def _store_held_by_gemini() -> bool:
    p = subprocess.run(["/usr/sbin/lsof", str(STORE_PATH)], capture_output=True, text=True)
    return p.returncode == 0 and bool(p.stdout.strip())


def _check_db(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RuntimeError("Gemini MCP cache integrity check failed.")


def _sync_closed(new_blob: bytes, pk: int) -> Path:
    parent = Path.home() / "Library/Application Support/fast-host-mcp/backups"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=time.strftime("gemini-%Y%m%d-%H%M%S-"), dir=parent))
    backup = directory / STORE_PATH.name
    backup.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(STORE_PATH.resolve().as_uri() + "?mode=rw", uri=True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _target(conn)
        if not row or row[0] != pk or row[-1] != _ENDPOINT:
            raise RuntimeError("The Gemini MCP entry changed before sync.")
        # Read from a separate connection while holding a write reservation. Includes committed WAL frames.
        with closing(_readonly()) as source, closing(sqlite3.connect(backup)) as snapshot:
            source.backup(snapshot)
            _check_db(snapshot)
            if _target(snapshot) != row:
                raise RuntimeError("Gemini MCP cache backup verification failed.")
        cur = conn.execute(
            "UPDATE ZPERSISTENTCUSTOMLOCALMCPSERVER "
            "SET ZNAME=?, ZSUPPORTEDOPERATIONSDATA=?, ZSERVERDESCRIPTION=?, Z_OPT=COALESCE(Z_OPT,1)+1 "
            "WHERE Z_PK=? AND ZCOMMAND=?",
            (LOCAL_NAME, new_blob, _rule_for(row[1]), pk, _ENDPOINT),
        )
        if cur.rowcount != 1 or _target(conn) != (pk, row[1], LOCAL_NAME, _rule_for(row[1]), new_blob, _ENDPOINT):
            raise RuntimeError("Gemini MCP cache update verification failed.")
        _check_db(conn)
    return directory


def sync_store(quit_and_reopen: bool = False) -> dict[str, Any]:
    if not STORE_PATH.is_file():
        raise FileNotFoundError(f"Store not found: {STORE_PATH}")
    live_tools = fetch_live_8788_tools()
    if not live_tools or len({t["name"] for t in live_tools}) != len(live_tools):
        raise RuntimeError("Missing or duplicate live MCP tools.")
    new_blob = build_coredata_ops_blob(live_tools)
    with closing(_readonly()) as conn:
        row = _target(conn)
        if not row or row[-1] != _ENDPOINT:
            raise RuntimeError("Expected a single matching Gemini MCP endpoint.")
        _check_db(conn)
    was_open = _store_held_by_gemini()
    if was_open and not quit_and_reopen:
        return {"ok": False, "code": "gemini_app_running", "error": "Quit Gemini.app or use --quit-and-reopen."}
    try:
        if was_open:
            subprocess.run(["/usr/bin/osascript", "-e", 'tell application "Gemini" to quit'], check=True, timeout=18)
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and _store_held_by_gemini():
                time.sleep(0.25)
        if _store_held_by_gemini():
            raise RuntimeError("Gemini.app still holds the MCP cache. No rows changed.")
        bak_root = _sync_closed(new_blob, row[0])
        st = audit_status()
    finally:
        if was_open:
            subprocess.run(["/usr/bin/open", "-a", "Gemini"], check=True)
    return {
        "ok": bool(st.get("in_sync")),
        "updated_rows": 1,
        "backup_dir": str(bak_root),
        "reopened_gemini": was_open,
        "post_status": st,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Audit & refresh Gemini.app local MCP schema cache")
    ap.add_argument("--status", action="store_true", help="Read-only schema drift check")
    ap.add_argument(
        "--sync",
        action="store_true",
        help="Sync Gemini's local display name, 8788 schema and routing (quit Gemini or use --quit-and-reopen)",
    )
    ap.add_argument(
        "--quit-and-reopen",
        action="store_true",
        help="Gracefully quit Gemini.app, sync SQLite store, and reopen Gemini.app",
    )
    ap.add_argument(
        "--repair-empty-config", action="store_true", help="Back up and repair only an empty local mcp_config.json"
    )
    args = ap.parse_args()

    if args.repair_empty_config:
        if args.sync or args.status:
            ap.error("Run --repair-empty-config separately.")
        res = repair_empty_config()
    elif args.sync:
        res = sync_store(quit_and_reopen=args.quit_and_reopen)
    else:
        res = audit_status()
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
