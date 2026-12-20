"""Project-scoped SQLite FTS5 memory ledger & index (inspired by Antigravity FTS + Codex isolation).

Design goals:
- Append-only verbatim storage per project: never loses older entries when MEMORY.md trims past 16 KB.
- Strict project isolation by default: memory_search only queries the bound project unless allow_outside=True.
- CJK + English friendly FTS5 indexing: spaces CJK codepoints in the FTS index column so Chinese phrases
  match accurately on every SQLite build without third-party tokenizers, with multi-term escaped LIKE fallback.
- Thin memory_index: lets a compacted long conversation rediscover its own project/inbox slug by date + keywords.
- Lazy backfill from existing .scratch/MEMORY.md files so older projects are immediately searchable.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

_MEM_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[str, int]] = set()
_CJK_RE = re.compile(r"([\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af])")
_WS_RE = re.compile(r"\s+")
_FTS_TOKEN_RE = re.compile(r"[\w\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+", re.UNICODE)
_MD_BULLET_RE = re.compile(r"^\s*-\s+(?:\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\]\s*)?(.*)$")
_MAX_MEMORY_OUT_CHARS = 28_000


def get_memory_db_path() -> Path:
    env_p = os.environ.get("FAST_HOST_MEMORY_DB", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
        return base / "fast-host-mcp" / "memory_index.db"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "fast-host-mcp" / "memory_index.db"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    return base / "fast-host-mcp" / "memory_index.db"


def _norm_project(project: str) -> str:
    s = (project or "").replace("\\", "/").strip().strip("/")
    if s.startswith("projects/") and len(s) > len("projects/"):
        s = s[len("projects/") :].strip("/")
    return s


def canonical_project_slug(project: str, proj_dir: Path | None = None, workspaces_root: Path | None = None) -> str:
    """Resolve a canonical project slug matching both on-disk MEMORY.md and SQLite ledger."""
    if proj_dir is not None and workspaces_root is not None:
        try:
            rel = proj_dir.resolve().relative_to(workspaces_root.resolve()).as_posix().strip("/")
            if rel:
                return _norm_project(rel)
        except ValueError:
            pass
    return _norm_project(project)


def _cjk_tokenize(text: str) -> str:
    """Insert spaces around CJK characters so SQLite unicode61 indexes Chinese/Japanese/Korean cleanly."""
    if not text:
        return ""
    spaced = _CJK_RE.sub(r" \1 ", text)
    return _WS_RE.sub(" ", spaced).strip()


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _merge_tags(existing_tags: str, new_tags: str) -> tuple[str, bool]:
    """Merge comma-separated tags preserving order (case-insensitive dedup)."""
    merged: list[str] = []
    seen: set[str] = set()
    for raw in (existing_tags or "").split(","):
        t = raw.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            merged.append(t)
    changed = False
    for raw in (new_tags or "").split(","):
        t = raw.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            merged.append(t)
            changed = True
    return ",".join(merged), changed


def _build_fts_query(query: str) -> str:
    """Turn a user query (Chinese, English, or mixed) into a safe FTS5 MATCH expression."""
    raw = (query or "").strip()
    if not raw or raw == "*":
        return ""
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
    db_path = get_memory_db_path().resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")

    cache_key: tuple[str, int] | None = None
    try:
        st = db_path.stat()
        if st.st_size > 0:
            cache_key = (str(db_path), st.st_ino)
    except OSError:
        cache_key = None

    if cache_key is None or cache_key not in _INITIALIZED_DBS:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        _ensure_schema(conn)
        try:
            st2 = db_path.stat()
            _INITIALIZED_DBS.add((str(db_path), st2.st_ino))
        except OSError:
            pass
    return conn


def _create_fts_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
            entry_id UNINDEXED,
            project UNINDEXED,
            tags,
            search_body,
            tokenize = 'unicode61 remove_diacritics 2',
            prefix = '1 2 3'
        )
        """
    )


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
        """
    )

    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'memory_fts'"
    ).fetchone()
    if row is None:
        _create_fts_table(conn)
        conn.commit()
    else:
        ddl = str(row["sql"] or "")
        if "project UNINDEXED" not in ddl:
            # Non-destructive migration from v1 schema where `project` was indexed as full-text.
            conn.execute("DROP TABLE memory_fts")
            _create_fts_table(conn)
            entries = conn.execute("SELECT id, project, tags, body FROM memory_entries ORDER BY id ASC").fetchall()
            for ent in entries:
                eid = int(ent["id"])
                conn.execute(
                    "INSERT INTO memory_fts(rowid, entry_id, project, tags, search_body) VALUES (?, ?, ?, ?, ?)",
                    (eid, eid, str(ent["project"]), _cjk_tokenize(str(ent["tags"])), _cjk_tokenize(str(ent["body"]))),
                )
            conn.commit()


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


def _insert_entry_unlocked(
    conn: sqlite3.Connection,
    proj: str,
    note: str,
    tags_clean: str,
    *,
    ts_override: str = "",
    epoch_override: float | None = None,
) -> tuple[int, bool, bool]:
    """Insert or deduplicate a single entry. Returns (entry_id, deduplicated, tags_merged)."""
    sha = hashlib.sha256(note.encode("utf-8")).hexdigest()
    existing = conn.execute(
        "SELECT id, tags FROM memory_entries WHERE project = ? AND body_sha256 = ? LIMIT 1",
        (proj, sha),
    ).fetchone()
    if existing is not None:
        eid = int(existing["id"])
        merged_tags, tags_changed = _merge_tags(str(existing["tags"] or ""), tags_clean)
        if tags_changed:
            conn.execute("UPDATE memory_entries SET tags = ? WHERE id = ?", (merged_tags, eid))
            conn.execute("DELETE FROM memory_fts WHERE rowid = ?", (eid,))
            conn.execute(
                "INSERT INTO memory_fts(rowid, entry_id, project, tags, search_body) VALUES (?, ?, ?, ?, ?)",
                (eid, eid, proj, _cjk_tokenize(merged_tags), _cjk_tokenize(note)),
            )
        return eid, True, tags_changed

    now = float(epoch_override) if epoch_override is not None else time.time()
    ts = ts_override or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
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
        INSERT INTO memory_fts(rowid, entry_id, project, tags, search_body)
        VALUES (?, ?, ?, ?, ?)
        """,
        (entry_id, entry_id, proj, _cjk_tokenize(tags_clean), _cjk_tokenize(note)),
    )
    return entry_id, False, False


def _parse_markdown_entries(md_text: str) -> list[tuple[str, str]]:
    """Extract (ts_str, body) entries from an existing .scratch/MEMORY.md file."""
    entries: list[tuple[str, str]] = []
    cur_ts = ""
    cur_lines: list[str] = []

    def _flush() -> None:
        nonlocal cur_ts, cur_lines
        body = "\n".join(cur_lines).strip()
        if body:
            entries.append((cur_ts, body))
        cur_ts = ""
        cur_lines = []

    for raw_line in md_text.splitlines():
        if raw_line.startswith("#"):
            _flush()
            continue
        m = _MD_BULLET_RE.match(raw_line)
        if m:
            _flush()
            cur_ts = (m.group(1) or "").strip()
            first = (m.group(2) or "").strip()
            if first:
                cur_lines.append(first)
            continue
        if not raw_line.strip():
            _flush()
            continue
        cur_lines.append(raw_line.rstrip())
    _flush()
    return entries


def sync_project_markdown(project: str, mem_md_path: Path) -> int:
    """Lazily backfill a legacy .scratch/MEMORY.md into SQLite if the project has no ledger entries yet."""
    proj = _norm_project(project)
    if not proj or not mem_md_path.is_file():
        return 0
    try:
        md_text = mem_md_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return 0
    if not md_text:
        return 0

    with _MEM_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM memory_entries WHERE project = ? LIMIT 1",
                (proj,),
            ).fetchone()
            if row is not None:
                return 0
            parsed = _parse_markdown_entries(md_text)
            if not parsed:
                return 0
            try:
                base_ep = float(mem_md_path.stat().st_mtime) - len(parsed)
            except OSError:
                base_ep = time.time() - len(parsed)
            added = 0
            for idx, (ts_raw, body) in enumerate(parsed):
                ts_norm = ts_raw if len(ts_raw) >= 19 else (f"{ts_raw}:00" if ts_raw else "")
                _, dedup, _ = _insert_entry_unlocked(
                    conn,
                    proj,
                    body,
                    "",
                    ts_override=ts_norm,
                    epoch_override=base_ep + idx * 0.001,
                )
                if not dedup:
                    added += 1
            if added:
                _refresh_project_summary(conn, proj)
                conn.commit()
            return added
        finally:
            conn.close()


def sync_workspaces_markdown(workspaces_root: Path) -> int:
    """Lazily discover and backfill any pre-existing .scratch/MEMORY.md files across Workspaces zones."""
    if not workspaces_root or not workspaces_root.is_dir():
        return 0
    candidates: list[tuple[str, Path]] = []
    for zone in ("projects", "inbox", "ops", "links"):
        zd = workspaces_root / zone
        if not zd.is_dir():
            continue
        try:
            for child in zd.iterdir():
                if child.name.startswith(".") or not child.is_dir():
                    continue
                mem_p = child / ".scratch" / "MEMORY.md"
                if mem_p.is_file():
                    slug = child.name if zone == "projects" else f"{zone}/{child.name}"
                    candidates.append((slug, mem_p))
        except OSError:
            continue
    if not candidates:
        return 0

    with _MEM_LOCK:
        conn = _connect()
        try:
            existing = {
                str(r["project"])
                for r in conn.execute("SELECT project FROM memory_projects").fetchall()
            }
        finally:
            conn.close()

    total_added = 0
    for slug, mem_p in candidates:
        if _norm_project(slug) not in existing:
            total_added += sync_project_markdown(slug, mem_p)
    return total_added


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
                conn.execute(
                    "DELETE FROM memory_fts WHERE rowid IN (SELECT id FROM memory_entries WHERE project = ?)",
                    (proj,),
                )
                conn.execute("DELETE FROM memory_entries WHERE project = ?", (proj,))
                conn.execute("DELETE FROM memory_projects WHERE project = ?", (proj,))
                conn.commit()
                return {"ok": True, "project": proj, "mode": "clear", "total_entries": 0}

            if not note:
                return {"ok": False, "error": "content is required"}

            if mode_norm == "overwrite":
                conn.execute(
                    "DELETE FROM memory_fts WHERE rowid IN (SELECT id FROM memory_entries WHERE project = ?)",
                    (proj,),
                )
                conn.execute("DELETE FROM memory_entries WHERE project = ?", (proj,))

            entry_id, dedup, tags_merged = _insert_entry_unlocked(conn, proj, note, tags_clean)
            cnt = _refresh_project_summary(conn, proj)
            conn.commit()
            return {
                "ok": True,
                "project": proj,
                "entry_id": entry_id,
                "deduplicated": dedup,
                "tags_merged": tags_merged,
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
    max_chars: int = 16_000,
) -> dict[str, Any]:
    """Search verbatim memory entries via FTS5 (with multi-term escaped LIKE fallback), scoped to project by default."""
    proj = _norm_project(project)
    search_all = bool(allow_outside)
    if not proj and not search_all:
        return {
            "ok": False,
            "code": "project_required",
            "error": "memory_search requires project='<slug>' by default (or pass allow_outside=True only when explicitly searching across projects).",
        }
    q_raw = (query or "").strip()
    q = "" if q_raw == "*" else q_raw
    lim = max(1, min(int(limit or 20), 100))
    budget = max(1000, min(int(max_chars or 16_000), _MAX_MEMORY_OUT_CHARS))

    with _MEM_LOCK:
        conn = _connect()
        try:
            rows: list[sqlite3.Row] = []
            strategy = "recent"

            if not q:
                if not search_all:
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
                        if not search_all:
                            rows = conn.execute(
                                """
                                SELECT e.id, e.project, e.ts, e.tags, e.body
                                FROM memory_fts f
                                JOIN memory_entries e ON e.id = f.rowid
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
                                JOIN memory_entries e ON e.id = f.rowid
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
                    terms = [t for t in _WS_RE.split(q) if t]
                    where_parts: list[str] = []
                    sql_params: list[Any] = []
                    if not search_all:
                        where_parts.append("project = ?")
                        sql_params.append(proj)
                    for term in terms:
                        pat = f"%{_escape_like(term)}%"
                        if search_all:
                            where_parts.append(
                                "(body LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\' OR project LIKE ? ESCAPE '\\')"
                            )
                            sql_params.extend([pat, pat, pat])
                        else:
                            where_parts.append("(body LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')")
                            sql_params.extend([pat, pat])
                    sql_params.append(lim)
                    sql = (
                        "SELECT id, project, ts, tags, body FROM memory_entries "
                        f"WHERE {' AND '.join(where_parts)} "
                        "ORDER BY created_epoch DESC, id DESC LIMIT ?"
                    )
                    rows = conn.execute(sql, sql_params).fetchall()
                    strategy = "like_fallback"

            matches: list[dict[str, Any]] = []
            used_chars = 0
            truncated = False
            for r in rows:
                body_txt = str(r["body"])
                if matches and (used_chars + len(body_txt) > budget):
                    truncated = True
                    break
                if len(body_txt) > budget:
                    body_txt = body_txt[: max(200, budget - 64)] + "\n...[truncated]"
                    truncated = True
                used_chars += len(body_txt)
                matches.append(
                    {
                        "id": int(r["id"]),
                        "project": str(r["project"]),
                        "ts": str(r["ts"]),
                        "tags": str(r["tags"]),
                        "body": body_txt,
                    }
                )
            return {
                "ok": True,
                "scope": "all_projects" if search_all else proj,
                "query": q,
                "strategy": strategy,
                "count": len(matches),
                "total_matched": len(rows),
                "truncated": truncated,
                "matches": matches,
            }
        finally:
            conn.close()


def list_memory_index(pattern: str = "", limit: int = 50) -> dict[str, Any]:
    """Return a thin project index (slug, count, last_updated, preview) for post-compaction re-anchoring."""
    raw_pat = (pattern or "").strip()
    pat = "" if raw_pat == "*" else raw_pat
    lim = max(1, min(int(limit or 50), 200))

    with _MEM_LOCK:
        conn = _connect()
        try:
            if pat:
                terms = [t for t in _WS_RE.split(pat) if t]
                where_parts: list[str] = []
                sql_params: list[Any] = []
                for term in terms:
                    lp = f"%{_escape_like(term)}%"
                    where_parts.append("(project LIKE ? ESCAPE '\\' OR recent_preview LIKE ? ESCAPE '\\')")
                    sql_params.extend([lp, lp])
                sql_params.append(lim)
                rows = conn.execute(
                    f"""
                    SELECT project, entry_count, last_updated, recent_preview
                    FROM memory_projects
                    WHERE {' AND '.join(where_parts)}
                    ORDER BY last_epoch DESC
                    LIMIT ?
                    """,
                    sql_params,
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
