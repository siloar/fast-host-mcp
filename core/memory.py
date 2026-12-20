"""Project-scoped SQLite FTS5 memory ledger & index (inspired by Antigravity FTS + Codex isolation).

Design goals:
- Append-only verbatim storage per project: never loses older entries when MEMORY.md trims past 16 KB.
- Strict project isolation by default: memory_search only queries the bound project unless allow_outside=True.
- CJK + English friendly FTS5 indexing: spaces CJK codepoints in the FTS index column so Chinese phrases
  match accurately on every SQLite build without third-party tokenizers, with LIKE fallback.
- Thin memory_index: lets a compacted long conversation rediscover its own project/inbox slug by date + keywords.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_MEM_LOCK = threading.Lock()
_CJK_RE = re.compile(r"([\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af])")
_WS_RE = re.compile(r"\s+")
_FTS_TOKEN_RE = re.compile(r"[\w\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+", re.UNICODE)


def get_memory_db_path() -> Path:
    env_p = os.environ.get("FAST_HOST_MEMORY_DB", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
        return base / "fast-host-mcp" / "memory_index.db"
    return Path.home() / "Library" / "Application Support" / "fast-host-mcp" / "memory_index.db"


def _norm_project(project: str) -> str:
    return (project or "").strip().strip("/")


def _cjk_tokenize(text: str) -> str:
    """Insert spaces around CJK characters so SQLite unicode61 indexes Chinese/Japanese/Korean cleanly."""
    if not text:
        return ""
    spaced = _CJK_RE.sub(r" \1 ", text)
    return _WS_RE.sub(" ", spaced).strip()


def _build_fts_query(query: str) -> str:
    """Turn a user query (Chinese, English, or mixed) into a safe FTS5 MATCH expression."""
    raw = (query or "").strip()
    if not raw:
        return ""
    # Split on whitespace first; inside each chunk, if it contains CJK, make a phrase of spaced CJK chars.
    clauses: list[str] = []
    for part in _WS_RE.split(raw):
        part = part.strip()
        if not part:
            continue
        if _CJK_RE.search(part):
            toks = _FTS_TOKEN_RE.findall(_cjk_tokenize(part))
            if toks:
                clauses.append('"' + " ".join(toks) + '"')
        else:
            toks = _FTS_TOKEN_RE.findall(part)
            for t in toks:
                if len(t) >= 2:
                    clauses.append(f'"{t}"*')
                else:
                    clauses.append(f'"{t}"')
    return " AND ".join(clauses)


def _connect() -> sqlite3.Connection:
    db_path = get_memory_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS memory_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            ts TEXT NOT NULL,
            created_epoch REAL NOT NULL,
            tags TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL,
            body_sha256 TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_memory_entries_proj_epoch
            ON memory_entries(project, created_epoch DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_memory_entries_proj_sha
            ON memory_entries(project, body_sha256);

        CREATE TABLE IF NOT EXISTS memory_projects (
            project TEXT PRIMARY KEY,
            entry_count INTEGER NOT NULL DEFAULT 0,
            last_updated TEXT NOT NULL,
            last_epoch REAL NOT NULL,
            recent_preview TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_memory_projects_epoch
            ON memory_projects(last_epoch DESC);

        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
            entry_id UNINDEXED,
            project,
            tags,
            search_body,
            tokenize = 'unicode61 remove_diacritics 2',
            prefix = '1 2 3'
        );
        """
    )


def _refresh_project_summary(conn: sqlite3.Connection, project: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt, MAX(created_epoch) AS max_ep FROM memory_entries WHERE project = ?",
        (project,),
    ).fetchone()
    cnt = int(row["cnt"]) if row else 0
    if cnt == 0:
        conn.execute("DELETE FROM memory_projects WHERE project = ?", (project,))
        return 0
    recent_rows = conn.execute(
        "SELECT ts, tags, body FROM memory_entries WHERE project = ? ORDER BY created_epoch DESC, id DESC LIMIT 3",
        (project,),
    ).fetchall()
    last_ts = str(recent_rows[0]["ts"])
    max_ep = float(row["max_ep"] or time.time())
    snippets: list[str] = []
    for r in recent_rows:
        piece = _WS_RE.sub(" ", str(r["body"])).strip()
        if r["tags"]:
            piece = f"[{r['tags']}] {piece}"
        if len(piece) > 100:
            piece = piece[:97] + "..."
        snippets.append(piece)
    preview = " | ".join(snippets)
    if len(preview) > 260:
        preview = preview[:257] + "..."
    conn.execute(
        """
        INSERT INTO memory_projects(project, entry_count, last_updated, last_epoch, recent_preview)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(project) DO UPDATE SET
            entry_count = excluded.entry_count,
            last_updated = excluded.last_updated,
            last_epoch = excluded.last_epoch,
            recent_preview = excluded.recent_preview
        """,
        (project, cnt, last_ts, max_ep, preview),
    )
    return cnt


def record_memory(
    project: str,
    body: str,
    tags: str = "",
    mode: str = "append",
) -> dict[str, Any]:
    """Append, overwrite, or clear entries for a single project in the SQLite FTS5 ledger."""
    proj = _norm_project(project)
    if not proj:
        return {"ok": False, "error": "project is required"}
    mode_norm = (mode or "append").strip().lower()
    note = (body or "").strip()
    tags_clean = (tags or "").strip()

    with _MEM_LOCK:
        conn = _connect()
        try:
            if mode_norm == "clear":
                conn.execute("DELETE FROM memory_fts WHERE project = ?", (proj,))
                conn.execute("DELETE FROM memory_entries WHERE project = ?", (proj,))
                conn.execute("DELETE FROM memory_projects WHERE project = ?", (proj,))
                conn.commit()
                return {"ok": True, "project": proj, "mode": "clear", "total_entries": 0}

            if not note:
                return {"ok": False, "error": "content is required"}

            if mode_norm == "overwrite":
                conn.execute("DELETE FROM memory_fts WHERE project = ?", (proj,))
                conn.execute("DELETE FROM memory_entries WHERE project = ?", (proj,))

            sha = hashlib.sha256(note.encode("utf-8")).hexdigest()
            existing = conn.execute(
                "SELECT id FROM memory_entries WHERE project = ? AND body_sha256 = ? LIMIT 1",
                (proj, sha),
            ).fetchone()
            if existing and mode_norm != "overwrite":
                cnt = _refresh_project_summary(conn, proj)
                conn.commit()
                return {
                    "ok": True,
                    "project": proj,
                    "entry_id": int(existing["id"]),
                    "deduplicated": True,
                    "total_entries": cnt,
                }

            now = time.time()
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            cur = conn.execute(
                """
                INSERT INTO memory_entries(project, ts, created_epoch, tags, body, body_sha256)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (proj, ts, now, tags_clean, note, sha),
            )
            entry_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO memory_fts(entry_id, project, tags, search_body)
                VALUES (?, ?, ?, ?)
                """,
                (entry_id, proj, _cjk_tokenize(tags_clean), _cjk_tokenize(note)),
            )
            cnt = _refresh_project_summary(conn, proj)
            conn.commit()
            return {
                "ok": True,
                "project": proj,
                "entry_id": entry_id,
                "deduplicated": False,
                "total_entries": cnt,
                "db_path": str(get_memory_db_path()),
            }
        finally:
            conn.close()


def search_memory(
    query: str,
    project: str = "",
    allow_outside: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    """Search verbatim memory entries via FTS5 (with LIKE fallback), scoped to project by default."""
    proj = _norm_project(project)
    if not proj and not allow_outside:
        return {
            "ok": False,
            "code": "project_required",
            "error": "memory_search requires project='<slug>' by default (or pass allow_outside=True only when explicitly searching across projects).",
        }
    q = (query or "").strip()
    lim = max(1, min(int(limit or 20), 100))

    with _MEM_LOCK:
        conn = _connect()
        try:
            rows: list[sqlite3.Row] = []
            strategy = "recent"

            if not q:
                if proj and not allow_outside:
                    rows = conn.execute(
                        """
                        SELECT id, project, ts, tags, body
                        FROM memory_entries
                        WHERE project = ?
                        ORDER BY created_epoch DESC, id DESC
                        LIMIT ?
                        """,
                        (proj, lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT id, project, ts, tags, body
                        FROM memory_entries
                        ORDER BY created_epoch DESC, id DESC
                        LIMIT ?
                        """,
                        (lim,),
                    ).fetchall()
            else:
                fts_q = _build_fts_query(q)
                if fts_q:
                    try:
                        if proj and not allow_outside:
                            rows = conn.execute(
                                """
                                SELECT e.id, e.project, e.ts, e.tags, e.body
                                FROM memory_fts f
                                JOIN memory_entries e ON e.id = f.entry_id
                                WHERE memory_fts MATCH ? AND e.project = ?
                                ORDER BY bm25(memory_fts), e.created_epoch DESC
                                LIMIT ?
                                """,
                                (fts_q, proj, lim),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                """
                                SELECT e.id, e.project, e.ts, e.tags, e.body
                                FROM memory_fts f
                                JOIN memory_entries e ON e.id = f.entry_id
                                WHERE memory_fts MATCH ?
                                ORDER BY bm25(memory_fts), e.created_epoch DESC
                                LIMIT ?
                                """,
                                (fts_q, lim),
                            ).fetchall()
                        strategy = "fts5"
                    except sqlite3.OperationalError:
                        rows = []

                if not rows:
                    like_pat = f"%{q}%"
                    if proj and not allow_outside:
                        rows = conn.execute(
                            """
                            SELECT id, project, ts, tags, body
                            FROM memory_entries
                            WHERE project = ? AND (body LIKE ? OR tags LIKE ?)
                            ORDER BY created_epoch DESC, id DESC
                            LIMIT ?
                            """,
                            (proj, like_pat, like_pat, lim),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT id, project, ts, tags, body
                            FROM memory_entries
                            WHERE body LIKE ? OR tags LIKE ? OR project LIKE ?
                            ORDER BY created_epoch DESC, id DESC
                            LIMIT ?
                            """,
                            (like_pat, like_pat, like_pat, lim),
                        ).fetchall()
                    strategy = "like_fallback"

            matches = [
                {
                    "id": int(r["id"]),
                    "project": str(r["project"]),
                    "ts": str(r["ts"]),
                    "tags": str(r["tags"]),
                    "body": str(r["body"]),
                }
                for r in rows
            ]
            return {
                "ok": True,
                "scope": "all_projects" if (allow_outside and not proj) else (proj or "all_projects"),
                "query": q,
                "strategy": strategy,
                "count": len(matches),
                "matches": matches,
            }
        finally:
            conn.close()


def list_memory_index(pattern: str = "", limit: int = 50) -> dict[str, Any]:
    """Return a thin project index (slug, count, last_updated, preview) for post-compaction re-anchoring."""
    pat = (pattern or "").strip()
    lim = max(1, min(int(limit or 50), 200))

    with _MEM_LOCK:
        conn = _connect()
        try:
            if pat:
                like_pat = f"%{pat}%"
                rows = conn.execute(
                    """
                    SELECT project, entry_count, last_updated, recent_preview
                    FROM memory_projects
                    WHERE project LIKE ? OR recent_preview LIKE ?
                    ORDER BY last_epoch DESC
                    LIMIT ?
                    """,
                    (like_pat, like_pat, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT project, entry_count, last_updated, recent_preview
                    FROM memory_projects
                    ORDER BY last_epoch DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            items = [
                {
                    "project": str(r["project"]),
                    "entry_count": int(r["entry_count"]),
                    "last_updated": str(r["last_updated"]),
                    "preview": str(r["recent_preview"]),
                }
                for r in rows
            ]
            return {
                "ok": True,
                "count": len(items),
                "db_path": str(get_memory_db_path()),
                "projects": items,
            }
        finally:
            conn.close()
