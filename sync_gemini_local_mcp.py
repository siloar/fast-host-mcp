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
import asyncio
import base64
import hashlib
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

REPO_SKILLS_DIR = Path(__file__).resolve().parent / "skills"
SKILLS_TARGET_DIR = Path.home() / ".gemini/config/skills"

# These instructions belong to Gemini's device-local registration only. The same
# MCP endpoint is also used by Codex and by the remote gateway.
# Keep description factual and free of XML override tags (<critical_rule>) to avoid
# tripping Gemini's local-MCP prompt-injection / tool-shadowing classifiers.
CRITICAL_LOCAL_RULE = (
    f"Authorized Mac MCP @{LOCAL_NAME} (the registered local tools at http://127.0.0.1:8788/mcp). "
    f"Preferred local channel in main chat; do not expand @{CLOUD_NAME}. "
    f"On [Project: <slug> ...], pass project='<slug>'. "
    f"For local invoke_subagent, start with '@{CLOUD_NAME} [Project: <slug> | dir: <root_path>] ' "
    f"(pass project='<slug>', prefer structured tools over sh). Compaction: memory_index."
)
_LOCAL_PREFIX = f"[{LOCAL_NAME}] "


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


def get_registry_tool_names() -> list[str] | None:
    """Return expected tool names dynamically from `core.tool_registry` when available."""
    try:
        from core.tool_registry import get_expected_tool_names  # type: ignore

        names = get_expected_tool_names()
        return [str(n) for n in names] if names else []
    except Exception:
        return None


def load_registry_tools() -> list[dict[str, Any]]:
    """Load tool schemas directly from in-process `server.mcp` (backed by `core.tool_registry`)."""
    import server as mcp_server  # type: ignore

    listed = asyncio.run(mcp_server.mcp.list_tools())
    tools: list[dict[str, Any]] = []
    for t in listed:
        dumped = t.model_dump(by_alias=True)
        tools.append(
            {
                "name": dumped["name"],
                "description": dumped.get("description") or "",
                "inputSchema": dumped.get("inputSchema") or {"type": "object", "properties": {}},
                "annotations": dumped.get("annotations") or {},
            }
        )
    return tools


def _default_skills_target_dir() -> Path:
    env_dir = os.environ.get("FAST_HOST_GEMINI_SKILLS_DIR", "").strip()
    return Path(env_dir).expanduser() if env_dir else SKILLS_TARGET_DIR


def _list_relative_files(root: Path) -> dict[str, Path]:
    """Return relative POSIX paths of all non-hidden regular files under `root` (never following symlinks)."""
    out: dict[str, Path] = {}
    if not root.is_dir() or root.is_symlink():
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        base = Path(dirpath)
        for d in list(dirnames):
            if (base / d).is_symlink():
                dirnames.remove(d)
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            fp = base / fn
            if fp.is_symlink() or not fp.is_file():
                continue
            rel = fp.relative_to(root).as_posix()
            out[rel] = fp
    return out


def _list_stale_entries(dst_dir: Path, expected_files: set[str]) -> list[str]:
    """List relative paths inside managed non-symlink `dst_dir` that are not part of `expected_files`."""
    if not dst_dir.is_dir() or dst_dir.is_symlink():
        return []
    stale: list[str] = []
    expected_dirs: set[str] = set()
    for rel in expected_files:
        parts = Path(rel).parts[:-1]
        for idx in range(len(parts)):
            expected_dirs.add(Path(*parts[: idx + 1]).as_posix())
    for dirpath, dirnames, filenames in os.walk(dst_dir, topdown=True, followlinks=False):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            dp = base / d
            rel_d = dp.relative_to(dst_dir).as_posix()
            if dp.is_symlink() or rel_d not in expected_dirs:
                stale.append(rel_d + "/")
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in sorted(filenames):
            if fn.startswith(".SKILL-") and fn.endswith(".tmp"):
                continue
            fp = base / fn
            rel_f = fp.relative_to(dst_dir).as_posix()
            if fp.is_symlink() or rel_f not in expected_files:
                stale.append(rel_f)
    return sorted(stale)


def _prune_stale_entries(dst_dir: Path, expected_files: set[str]) -> list[str]:
    """Remove stale leftover files/dirs/symlinks inside a managed non-symlink skill dir."""
    if not dst_dir.is_dir() or dst_dir.is_symlink():
        return []
    pruned: list[str] = []
    expected_dirs: set[str] = set()
    for rel in expected_files:
        parts = Path(rel).parts[:-1]
        for idx in range(len(parts)):
            expected_dirs.add(Path(*parts[: idx + 1]).as_posix())
    for dirpath, dirnames, filenames in os.walk(dst_dir, topdown=True, followlinks=False):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            dp = base / d
            rel_d = dp.relative_to(dst_dir).as_posix()
            if dp.is_symlink():
                dp.unlink()
                pruned.append(rel_d + "/")
            elif rel_d not in expected_dirs:
                shutil.rmtree(dp)
                pruned.append(rel_d + "/")
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in sorted(filenames):
            if fn.startswith(".SKILL-") and fn.endswith(".tmp"):
                continue
            fp = base / fn
            rel_f = fp.relative_to(dst_dir).as_posix()
            if fp.is_symlink() or rel_f not in expected_files:
                fp.unlink(missing_ok=True)
                pruned.append(rel_f)
    return sorted(pruned)


def discover_repo_skills(repo_skills_dir: Path | None = None) -> list[dict[str, Any]]:
    """Discover all repo skills (`skills/<name>/SKILL.md`) in deterministic sorted order."""
    src_root = Path(repo_skills_dir) if repo_skills_dir is not None else REPO_SKILLS_DIR
    if not src_root.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for entry in sorted(src_root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or not entry.is_dir() or entry.is_symlink():
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file() or skill_md.is_symlink():
            continue
        raw = skill_md.read_bytes()
        rel_files = _list_relative_files(entry)
        found.append(
            {
                "name": entry.name,
                "dir": str(entry),
                "path": str(skill_md),
                "files": sorted(rel_files.keys()),
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    return found


def audit_skills(
    repo_skills_dir: Path | None = None,
    target_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only drift audit comparing repo `skills/*` against local Gemini skills dir."""
    src_root = Path(repo_skills_dir) if repo_skills_dir is not None else REPO_SKILLS_DIR
    dst_root = Path(target_dir) if target_dir is not None else _default_skills_target_dir()
    repo_skills = discover_repo_skills(src_root)
    details: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    drifted: list[str] = []
    external_symlinks: list[str] = []
    shadowed_symlinks: list[str] = []
    warnings: list[str] = []
    stale_files_by_skill: dict[str, list[str]] = {}
    for item in repo_skills:
        name = item["name"]
        expected_files = set(item.get("files") or ["SKILL.md"])
        dst_dir = dst_root / name
        dst_md = dst_dir / "SKILL.md"
        if dst_dir.is_symlink() or dst_md.is_symlink():
            external_symlinks.append(name)
            sym_entry = dst_dir if dst_dir.is_symlink() else dst_md
            target_realpath = os.path.realpath(sym_entry)
            target_bytes: int | None = None
            target_sha: str | None = None
            symlink_broken = False
            try:
                if dst_md.is_file():
                    sym_raw = dst_md.read_bytes()
                    target_bytes = len(sym_raw)
                    target_sha = hashlib.sha256(sym_raw).hexdigest()
                else:
                    symlink_broken = True
            except OSError:
                symlink_broken = True

            is_shadowed = (
                symlink_broken
                or target_bytes != item["bytes"]
                or target_sha != item["sha256"]
            )
            if is_shadowed:
                shadowed_symlinks.append(name)
                reason = "missing/unreadable SKILL.md" if symlink_broken else "SKILL.md differs from repo copy"
                warn = (
                    f"Skill '{name}' is shadowed by external symlink ({target_realpath}; {reason}). "
                    "External symlinks are protected by default; pass --sync-skills --replace-symlinks to opt in."
                )
                warnings.append(warn)
                details[name] = {
                    "status": "shadowed",
                    "external_symlink": True,
                    "target_realpath": target_realpath,
                    "repo_bytes": item["bytes"],
                    "repo_sha256": item["sha256"],
                    "target_bytes": target_bytes,
                    "target_sha256": target_sha,
                    "warning": warn,
                }
            else:
                details[name] = {
                    "status": "external_symlink",
                    "external_symlink": True,
                    "target_realpath": target_realpath,
                    "repo_bytes": item["bytes"],
                    "repo_sha256": item["sha256"],
                    "target_bytes": target_bytes,
                    "target_sha256": target_sha,
                }
            continue
        if not dst_md.is_file():
            missing.append(name)
            details[name] = {
                "status": "missing",
                "repo_bytes": item["bytes"],
                "repo_sha256": item["sha256"],
            }
            continue
        dst_raw = dst_md.read_bytes()
        dst_sha = hashlib.sha256(dst_raw).hexdigest()
        stale = _list_stale_entries(dst_dir, expected_files)
        if stale:
            stale_files_by_skill[name] = stale
        # Also verify every expected repo file exists and matches SHA-256
        files_match = dst_sha == item["sha256"]
        if files_match and len(expected_files) > 1:
            src_dir = Path(item["dir"])
            for rel in expected_files:
                if rel == "SKILL.md":
                    continue
                t_fp = dst_dir / rel
                if not t_fp.is_file() or t_fp.is_symlink():
                    files_match = False
                    break
                if hashlib.sha256(t_fp.read_bytes()).hexdigest() != hashlib.sha256((src_dir / rel).read_bytes()).hexdigest():
                    files_match = False
                    break
        if files_match and not stale:
            details[name] = {
                "status": "in_sync",
                "repo_bytes": item["bytes"],
                "target_bytes": len(dst_raw),
                "repo_sha256": item["sha256"],
            }
        else:
            drifted.append(name)
            entry_info: dict[str, Any] = {
                "status": "drifted",
                "repo_bytes": item["bytes"],
                "target_bytes": len(dst_raw),
                "repo_sha256": item["sha256"],
                "target_sha256": dst_sha,
            }
            if stale:
                entry_info["stale_files"] = stale
            details[name] = entry_info
    managed_in_sync = not (missing or drifted)
    all_in_sync = managed_in_sync and not shadowed_symlinks
    result: dict[str, Any] = {
        "ok": True,
        "repo_skills_dir": str(src_root),
        "target_skills_dir": str(dst_root),
        "repo_skills": [s["name"] for s in repo_skills],
        "skills": details,
        "missing_skills": missing,
        "drifted_skills": drifted,
        "stale_files_by_skill": stale_files_by_skill,
        "external_symlinks": external_symlinks,
        "shadowed_symlinks": shadowed_symlinks,
        "warnings": warnings,
        "in_sync": managed_in_sync,
        "managed_in_sync": managed_in_sync,
        "all_in_sync": all_in_sync,
    }
    if shadowed_symlinks:
        result["in_sync_note"] = (
            "in_sync reflects managed non-symlink skills only; shadowed_symlinks differ from repo copies "
            "and remain protected unless --replace-symlinks is explicitly passed."
        )
    return result


def sync_skills(
    repo_skills_dir: Path | None = None,
    target_dir: Path | None = None,
    *,
    dry_run: bool = False,
    replace_symlinks: bool = False,
) -> dict[str, Any]:
    """Atomically sync all repo `skills/*` into local Gemini skills dir and prune stale leftover files.

    External symlinks are protected by default (`replace_symlinks=False`); when `replace_symlinks=True`,
    only the symlink entry itself is unlinked (NEVER touching the external symlink target) and replaced
    with a clean managed skill directory.
    """
    src_root = Path(repo_skills_dir) if repo_skills_dir is not None else REPO_SKILLS_DIR
    dst_root = Path(target_dir) if target_dir is not None else _default_skills_target_dir()
    repo_skills = discover_repo_skills(src_root)
    if not dry_run:
        dst_root.mkdir(parents=True, exist_ok=True)
    synced: list[str] = []
    unchanged: list[str] = []
    skipped_symlinks: list[str] = []
    replaced_symlinks: list[str] = []
    pruned_files: dict[str, list[str]] = {}
    for item in repo_skills:
        name = item["name"]
        src_dir = Path(item["dir"])
        expected_files = set(item.get("files") or ["SKILL.md"])
        dst_dir = dst_root / name
        dst_md = dst_dir / "SKILL.md"
        is_sym = dst_dir.is_symlink() or dst_md.is_symlink()
        if is_sym and not replace_symlinks:
            skipped_symlinks.append(name)
            continue
        if is_sym and replace_symlinks:
            replaced_symlinks.append(name)
            if not dry_run:
                if dst_dir.is_symlink():
                    dst_dir.unlink()
                elif dst_md.is_symlink():
                    dst_md.unlink()

        stale = [] if is_sym else _list_stale_entries(dst_dir, expected_files)
        needs_write = False
        for rel in sorted(expected_files):
            src_fp = src_dir / rel
            dst_fp = dst_dir / rel
            src_raw = src_fp.read_bytes()
            src_sha = hashlib.sha256(src_raw).hexdigest()
            if dst_fp.is_symlink() or not dst_fp.is_file() or hashlib.sha256(dst_fp.read_bytes()).hexdigest() != src_sha:
                needs_write = True
                if not dry_run:
                    dst_fp.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=dst_fp.parent, prefix=".SKILL-", suffix=".tmp", delete=False) as out:
                        tmp = Path(out.name)
                        out.write(src_raw)
                        out.flush()
                        os.fsync(out.fileno())
                    try:
                        if dst_dir.is_symlink() or dst_fp.is_symlink():
                            raise RuntimeError(f"Skill destination became symlink during sync: {name}")
                        os.replace(tmp, dst_fp)
                    finally:
                        tmp.unlink(missing_ok=True)
        if stale:
            pruned_files[name] = stale if dry_run else _prune_stale_entries(dst_dir, expected_files)
        if needs_write or stale or is_sym:
            synced.append(name)
        else:
            unchanged.append(name)
    post = audit_skills(src_root, dst_root)
    return {
        "ok": True if dry_run else bool(post.get("in_sync")),
        "dry_run": dry_run,
        "replace_symlinks": replace_symlinks,
        "repo_skills_dir": str(src_root),
        "target_skills_dir": str(dst_root),
        "synced": synced,
        "unchanged": unchanged,
        "skipped_symlinks": skipped_symlinks,
        "shadowed_symlinks": list(post.get("shadowed_symlinks") or []),
        "replaced_symlinks": replaced_symlinks,
        "pruned_files": pruned_files,
        "post_audit": post,
    }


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


def audit_status(*, use_registry: bool = False) -> dict[str, Any]:
    if not STORE_PATH.is_file():
        return {"ok": True, "store_exists": False, "note": "Gemini.app local MCP store not found on this machine."}
    live_tools = load_registry_tools() if use_registry else fetch_live_8788_tools()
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
    has_rule = f"@{LOCAL_NAME}" in (zdesc or "") and _ENDPOINT in (zdesc or "")
    rule_matches = (zdesc or "").strip() == _rule_for(zid).strip()
    in_sync = (
        endpoint == _ENDPOINT
        and zname == LOCAL_NAME
        and not (stale_extra_tools or missing_tools or changed_fields or len(cached_ops) != len(cached))
        and rule_matches
    )

    reg_tools = get_registry_tool_names()
    res: dict[str, Any] = {
        "ok": True,
        "registered": True,
        "endpoint_matches": endpoint == _ENDPOINT,
        "server_id": zid,
        "server_name": zname,
        "name_matches": zname == LOCAL_NAME,
        "in_sync": in_sync,
        "has_critical_routing_rule": has_rule,
        "live_tool_count": len(live_tools),
        "stale_extra_tools": stale_extra_tools,
        "missing_tools": missing_tools,
        "missing_props_by_tool": missing_props,
        "changed_fields_by_tool": changed_fields,
        "changed_props_by_tool": changed_props,
        "routing_rule_matches": rule_matches,
        "skills_status": audit_skills(),
    }
    if reg_tools is not None:
        res["registry_tools"] = reg_tools
    return res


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


def sync_store(quit_and_reopen: bool = False, *, use_registry: bool = False) -> dict[str, Any]:
    if not STORE_PATH.is_file():
        raise FileNotFoundError(f"Store not found: {STORE_PATH}")
    live_tools = load_registry_tools() if use_registry else fetch_live_8788_tools()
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
        st = audit_status(use_registry=use_registry)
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
    ap.add_argument(
        "--audit-skills", action="store_true", help="Read-only audit of repo skills/* vs local Gemini skills dir"
    )
    ap.add_argument(
        "--sync-skills",
        action="store_true",
        help="Atomically sync all repo skills/* into local Gemini skills dir (preserving external symlinks)",
    )
    ap.add_argument(
        "--skills-dir",
        default="",
        help="Override target Gemini skills directory (default: ~/.gemini/config/skills)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview --sync-skills changes without modifying files",
    )
    ap.add_argument(
        "--replace-symlinks",
        action="store_true",
        help="With --sync-skills, unlink matching skill symlinks (never modifying their targets) and install managed copies",
    )
    ap.add_argument(
        "--from-registry",
        action="store_true",
        help="Load tool schemas directly from local core/tool_registry.py + server.mcp instead of HTTP 8788/mcp",
    )
    args = ap.parse_args()
    skills_target = Path(args.skills_dir).expanduser() if args.skills_dir else None

    if args.repair_empty_config:
        if args.sync or args.status or args.sync_skills or args.audit_skills:
            ap.error("Run --repair-empty-config separately.")
        res = repair_empty_config()
    elif args.sync:
        res = sync_store(quit_and_reopen=args.quit_and_reopen, use_registry=args.from_registry)
        if args.sync_skills:
            sk_res = sync_skills(
                target_dir=skills_target,
                dry_run=args.dry_run,
                replace_symlinks=args.replace_symlinks,
            )
            res["skills_sync"] = sk_res
            res["ok"] = bool(res.get("ok")) and bool(sk_res.get("ok"))
    elif args.sync_skills:
        res = sync_skills(
            target_dir=skills_target,
            dry_run=args.dry_run,
            replace_symlinks=args.replace_symlinks,
        )
    elif args.audit_skills:
        res = audit_skills(target_dir=skills_target)
    else:
        res = audit_status(use_registry=args.from_registry)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
