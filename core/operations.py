"""Durable duplicate suppression for opt-in project batches. Never persist tool bodies."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from core.runtime import _CHANNEL_CTX, parse_channel
from core.workspace import _resolve_project_dir

_RECEIPT_TTL_SEC = 7 * 24 * 3600


def get_receipts_dir() -> Path:
    rt_env = os.environ.get("FAST_HOST_RUNTIME_DIR", "").strip()
    if rt_env:
        return Path(rt_env).expanduser() / "receipts"
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
        return base / "fast-host-mcp" / "receipts"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "fast-host-mcp" / "receipts"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    return base / "fast-host-mcp" / "receipts"


_INIT_RUNTIME_DIR = os.environ.get("FAST_HOST_RUNTIME_DIR", "")
_DIRECTORY = get_receipts_dir()
_INIT_DIRECTORY = _DIRECTORY
_LOCK = threading.Lock()
_ACTIVE: set[str] = set()


def _active_directory() -> Path:
    if _DIRECTORY != _INIT_DIRECTORY:
        return _DIRECTORY
    if os.environ.get("FAST_HOST_RUNTIME_DIR", "") != _INIT_RUNTIME_DIR:
        return get_receipts_dir()
    return _DIRECTORY


def _digest(obj: Any) -> str:
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _connect() -> sqlite3.Connection:
    directory = _active_directory()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = directory / "operations.sqlite3"
    os.close(os.open(db, os.O_CREAT | os.O_WRONLY, 0o600))
    conn = sqlite3.connect(db, timeout=10)
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, signature TEXT NOT NULL, "
        "started INTEGER NOT NULL, result TEXT, agent_id TEXT NOT NULL DEFAULT '')"
    )
    cols = {row[1] for row in db.execute("PRAGMA table_info(receipts)").fetchall()}
    if "agent_id" not in cols:
        db.execute("ALTER TABLE receipts ADD COLUMN agent_id TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS idx_receipts_started ON receipts(started)")


def _receipt(summary: dict[str, Any]) -> dict[str, Any]:
    # A receipt describes dispatch only. Background job completion still needs bg(result).
    visible = ("ok", "status", "completed", "exit_code", "code", "bg_name", "checkpoint_id")
    steps = [
        {"index": step["index"], "tool": step["tool"], **{k: step["result"][k] for k in visible if k in step["result"]}}
        for step in summary["results"]
    ]
    return {
        **{k: v for k, v in summary.items() if k not in ("results", "executed", "skipped")},
        "original_executed": summary["executed"],
        "original_skipped": summary["skipped"],
        "steps": steps,
    }


def run_once(
    operation_id: str,
    calls: list[dict[str, Any]],
    stop_on_error: bool,
    compact: bool,
    dispatch: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Commit a claim before invoking tools. Never rerun a claim with an uncertain outcome."""

    def reject(code: str, error: str) -> dict[str, Any]:
        return dict(
            ok=False, code=code, error=error, operation_id=operation_id, executed=0, skipped=len(calls), results=[]
        )

    if operation_id != operation_id.strip() or not 1 <= len(operation_id) <= 128 or not operation_id.isprintable():
        return reject("invalid_operation_id", "Use 1-128 printable characters without surrounding whitespace.")
    try:
        projects = set()
        for item in calls:
            args = item.get("args")
            project = args.get("project") if isinstance(args, dict) else None
            if not isinstance(project, str) or not project.strip().strip("/") or not isinstance(item.get("tool"), str):
                raise ValueError
            projects.add(_resolve_project_dir(project, auto_create=False))
        if len(projects) != 1:
            raise ValueError
        proj_str = str(projects.pop())
        base_ch, agent_id = parse_channel(_CHANNEL_CTX.get())
        key = _digest([proj_str, operation_id, agent_id]) if agent_id else _digest([proj_str, operation_id])
        caller_sig = f"{base_ch}:{agent_id}" if agent_id else base_ch
        signature = _digest([calls, stop_on_error, compact, caller_sig])
    except (ValueError, TypeError, OSError):
        return reject("invalid_operation_scope", "A keyed batch needs one explicit project shared by all steps.")

    try:
        with _LOCK, closing(_connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _ensure_schema(db)
            now_ts = int(time.time())
            db.execute("DELETE FROM receipts WHERE started < ?", (now_ts - _RECEIPT_TTL_SEC,))
            row = db.execute("SELECT signature, result FROM receipts WHERE id=?", (key,)).fetchone()
            if row:
                if row[0] != signature:
                    return reject("operation_conflict", "This operation_id already belongs to a different request.")
                if row[1] is None:
                    if key in _ACTIVE:
                        return reject("operation_in_progress", "Still running. Retry the same request later.")
                    return reject(
                        "unknown_outcome", "Dispatch may have been interrupted. Inspect effects before proceeding."
                    )
                return {
                    **json.loads(row[1]),
                    "replayed": True,
                    "receipt_only": True,
                    "executed": 0,
                    "skipped": len(calls),
                    "results": [],
                }
            db.execute(
                "INSERT INTO receipts (id, signature, started, result, agent_id) VALUES (?, ?, ?, NULL, ?)",
                (key, signature, now_ts, agent_id),
            )
            db.commit()
            _ACTIVE.add(key)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return reject("receipt_unavailable", "Cannot verify this operation. No steps were started.")

    try:
        summary = dispatch()
        summary.update(operation_id=operation_id, replayed=False)
        try:
            with _LOCK, closing(_connect()) as db, db:
                cur = db.execute(
                    "UPDATE receipts SET result=? WHERE id=? AND signature=?",
                    (json.dumps(_receipt(summary)), key, signature),
                )
                if cur.rowcount != 1:
                    raise sqlite3.DatabaseError("lost claim")
        except (OSError, sqlite3.Error, ValueError, TypeError):
            summary.update(
                ok=False,
                code="receipt_failed",
                error="Steps ran but their receipt could not be saved. Inspect results before retrying.",
            )
        return summary
    finally:
        with _LOCK:
            _ACTIVE.discard(key)
