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
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)
_MEM_LOCK = threading.Lock()
_SPILL_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[str, int]] = set()
_INITIALIZED_SPILL_DBS: set[tuple[str, int]] = set()
_SPILL_MAX_KEEP_DEFAULT = 300
_SPILL_TTL_SECONDS = 86400.0
_SPILL_VACUUM_EVERY_N = 100
_SPILL_EVICTION_COUNT = 0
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


def get_spill_db_path() -> Path:
    """Dedicated ephemeral SQLite path for spill_chunks/FTS (isolated from memory_index.db)."""
    env_spill = os.environ.get("FAST_HOST_SPILL_DB", "").strip()
    if env_spill:
        return Path(env_spill).expanduser()
    env_rt = os.environ.get("FAST_HOST_RUNTIME_DIR", "").strip()
    if env_rt:
        return Path(env_rt).expanduser() / "fast-host-mcp-logs" / "spill_index.db"
    rt_mod = sys.modules.get("core.runtime")
    if rt_mod is not None:
        bg_dir = getattr(rt_mod, "BG_LOG_DIR", None)
        if isinstance(bg_dir, Path):
            return bg_dir / "spill_index.db"
    env_mem = os.environ.get("FAST_HOST_MEMORY_DB", "").strip()
    if env_mem:
        return Path(env_mem).expanduser().parent / "spill_index.db"
    default_root = Path(tempfile.gettempdir() if os.name == "nt" else "/tmp")
    return default_root / "fast-host-mcp-logs" / "spill_index.db"


def _norm_project(project: str) -> str:
    s = (project or "").replace("\\", "/").strip().strip("/")
    if s.startswith("projects/") and len(s) > len("projects/"):
        s = s[len("projects/") :].strip("/")
    return s


def canonical_project_slug(project: str, proj_dir: Path | None = None, workspaces_root: Path | None = None) -> str:
    """Resolve a canonical project slug matching both on-disk MEMORY.md and SQLite ledger."""
    if proj_dir is not None:
        try:
            rp = proj_dir.resolve()
        except OSError:
            rp = proj_dir
        if workspaces_root is not None:
            try:
                rel = rp.relative_to(workspaces_root.resolve()).as_posix().strip("/")
                if rel:
                    return _norm_project(rel)
            except ValueError:
                pass
        try:
            with _MEM_LOCK:
                conn = _connect()
                try:
                    row = conn.execute(
                        "SELECT slug FROM projects_registry WHERE root_path = ? LIMIT 1",
                        (str(rp),),
                    ).fetchone()
                finally:
                    conn.close()
            if row and str(row["slug"]).strip():
                return _norm_project(str(row["slug"]))
        except Exception:
            pass
        if not (project or "").strip():
            return _norm_project(rp.name)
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
    conn.execute("PRAGMA synchronous=NORMAL;")

    cache_key: tuple[str, int] | None = None
    try:
        st = db_path.stat()
        if st.st_size > 0:
            cache_key = (str(db_path), st.st_ino)
    except OSError:
        cache_key = None

    if cache_key is None or cache_key not in _INITIALIZED_DBS:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL;")
        conn.execute("PRAGMA journal_mode=WAL;")
        _ensure_schema(conn)
        try:
            st2 = db_path.stat()
            _INITIALIZED_DBS.add((str(db_path), st2.st_ino))
        except OSError:
            pass
    return conn


def _ensure_spill_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS spill_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            out_id TEXT NOT NULL,
            path TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            label TEXT NOT NULL DEFAULT 'out',
            chunk_idx INTEGER NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL,
            created_epoch REAL NOT NULL,
            body TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_spill_chunks_out_id
            ON spill_chunks(out_id, chunk_idx);
        CREATE INDEX IF NOT EXISTS idx_spill_chunks_created
            ON spill_chunks(created_epoch DESC, out_id);
        CREATE INDEX IF NOT EXISTS idx_spill_chunks_proj
            ON spill_chunks(project, created_epoch DESC);
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS spill_chunks_fts USING fts5(
            chunk_id UNINDEXED,
            out_id UNINDEXED,
            project UNINDEXED,
            search_body,
            tokenize = 'unicode61 remove_diacritics 2',
            prefix = '1 2 3'
        )
        """
    )
    conn.commit()


def _connect_spill() -> sqlite3.Connection:
    db_path = get_spill_db_path().resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA synchronous=NORMAL;")

    cache_key: tuple[str, int] | None = None
    try:
        st = db_path.stat()
        if st.st_size > 0:
            cache_key = (str(db_path), st.st_ino)
    except OSError:
        cache_key = None

    if cache_key is None or cache_key not in _INITIALIZED_SPILL_DBS:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL;")
        conn.execute("PRAGMA journal_mode=WAL;")
        _ensure_spill_schema(conn)
        try:
            st2 = db_path.stat()
            _INITIALIZED_SPILL_DBS.add((str(db_path), st2.st_ino))
        except OSError:
            pass
    return conn


def compact_memory_db(db_path: str | Path | None = None) -> dict[str, Any]:
    """Drop legacy spill_chunks tables from memory_index.db, enable incremental auto_vacuum, and VACUUM."""
    target = Path(db_path).expanduser().resolve() if db_path is not None else get_memory_db_path().resolve()
    if not target.is_file():
        return {"ok": False, "code": "not_found", "path": str(target)}
    with _MEM_LOCK:
        before_bytes = target.stat().st_size
        conn = sqlite3.connect(str(target), timeout=15.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("DROP TABLE IF EXISTS spill_chunks_fts")
            conn.execute("DROP TABLE IF EXISTS spill_chunks")
            conn.execute("DROP INDEX IF EXISTS idx_spill_chunks_out_id")
            conn.execute("DROP INDEX IF EXISTS idx_spill_chunks_created")
            conn.execute("DROP INDEX IF EXISTS idx_spill_chunks_proj")
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL;")
            conn.execute("VACUUM;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            auto_vac = int(conn.execute("PRAGMA auto_vacuum;").fetchone()[0])
            existing_tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            table_counts: dict[str, int] = {}
            for tbl in (
                "memory_entries",
                "memory_projects",
                "projects_registry",
                "conv_projects",
                "conv_catalog",
                "project_todos",
                "workspace_state",
            ):
                if tbl in existing_tables:
                    table_counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
        finally:
            conn.close()
        stale_keys = [k for k in _INITIALIZED_DBS if k[0] == str(target)]
        for k in stale_keys:
            _INITIALIZED_DBS.discard(k)
        after_bytes = target.stat().st_size
        return {
            "ok": True,
            "path": str(target),
            "before_bytes": before_bytes,
            "after_bytes": after_bytes,
            "reclaimed_bytes": max(0, before_bytes - after_bytes),
            "auto_vacuum": auto_vac,
            "table_counts": table_counts,
        }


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

        CREATE TABLE IF NOT EXISTS projects_registry (
            slug TEXT PRIMARY KEY,
            root_path TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL DEFAULT 'workspace',
            display_name TEXT NOT NULL DEFAULT '',
            stack TEXT NOT NULL DEFAULT '',
            git_branch TEXT NOT NULL DEFAULT '',
            pinned INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            last_used_epoch REAL NOT NULL DEFAULT 0,
            created_epoch REAL NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS workspace_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_epoch REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS project_todos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            priority INTEGER NOT NULL DEFAULT 1,
            notes TEXT NOT NULL DEFAULT '',
            created_epoch REAL NOT NULL,
            updated_epoch REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_project_todos_proj_status
            ON project_todos(project, status, priority, id);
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
    """Lazily discover and backfill any pre-existing .scratch/MEMORY.md files across Workspaces & registered projects."""
    candidates: list[tuple[str, Path]] = []
    seen_paths: set[str] = set()

    # 1. Check registered projects (including external repos outside WORKSPACES_ROOT) first
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                reg_rows = conn.execute(
                    "SELECT slug, root_path FROM projects_registry"
                ).fetchall()
            finally:
                conn.close()
        for r in reg_rows:
            slug = str(r["slug"] or "").strip()
            rp_str = str(r["root_path"] or "").strip()
            if not slug or not rp_str:
                continue
            mem_p = Path(rp_str) / ".scratch" / "MEMORY.md"
            try:
                if mem_p.is_file():
                    key = str(mem_p.resolve())
                    if key not in seen_paths:
                        seen_paths.add(key)
                        candidates.append((slug, mem_p))
            except OSError:
                continue
    except Exception:
        pass

    # 2. Check legacy Workspaces zones
    if workspaces_root and workspaces_root.is_dir():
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
                        try:
                            key = str(mem_p.resolve())
                        except OSError:
                            key = str(mem_p)
                        if key in seen_paths:
                            continue
                        seen_paths.add(key)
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


_SPILL_CHUNK_TARGET_CHARS = 1_500
_SPILL_SNIPPET_MAX_CHARS = 600
_SPILL_MAX_DISK_READ_BYTES = 8 * 1024 * 1024


def _chunk_spill_lines(content: str, target_chars: int = _SPILL_CHUNK_TARGET_CHARS) -> list[tuple[int, int, str]]:
    """Split text into ~1,500-char line-aligned chunks with 1-indexed (line_start, line_end, text)."""
    if not content:
        return []
    lines = content.splitlines()
    if not lines:
        return []
    chunks: list[tuple[int, int, str]] = []
    cur_lines: list[str] = []
    cur_len = 0
    chunk_start = 1

    def _flush(end_line: int) -> None:
        nonlocal cur_lines, cur_len
        if cur_lines:
            chunks.append((chunk_start, end_line, "\n".join(cur_lines)))
            cur_lines = []
            cur_len = 0

    for lineno, line in enumerate(lines, start=1):
        if len(line) > target_chars:
            _flush(lineno - 1)
            for off in range(0, len(line), target_chars):
                chunks.append((lineno, lineno, line[off : off + target_chars]))
            chunk_start = lineno + 1
            continue
        added = len(line) + (1 if cur_lines else 0)
        if cur_lines and (cur_len + added > target_chars):
            _flush(lineno - 1)
            chunk_start = lineno
        if not cur_lines:
            chunk_start = lineno
        cur_lines.append(line)
        cur_len += added

    _flush(len(lines))
    return chunks


def _build_spill_snippet(
    body: str,
    line_start: int,
    line_end: int,
    pattern: str,
    max_chars: int = _SPILL_SNIPPET_MAX_CHARS,
) -> tuple[int, int, str]:
    """Extract a focused snippet around matching lines within a spill chunk."""
    if not body:
        return line_start, line_end, ""
    if len(body) <= max_chars and not pattern:
        return line_start, line_end, body
    lines = body.splitlines()
    terms = [t.lower() for t in _WS_RE.split(pattern.strip()) if t] if pattern and pattern != "*" else []
    if not lines:
        return line_start, line_end, body[:max_chars]

    hit_idx = -1
    if terms:
        for i, ln in enumerate(lines):
            low = ln.lower()
            if all(t in low for t in terms):
                hit_idx = i
                break
        if hit_idx < 0:
            for i, ln in enumerate(lines):
                low = ln.lower()
                if any(t in low for t in terms):
                    hit_idx = i
                    break

    if len(body) <= max_chars:
        return line_start, line_end, body

    if hit_idx < 0:
        # Single long line or unmatched fallback: center on first substring hit if any.
        if terms:
            low_body = body.lower()
            pos = low_body.find(terms[0])
            if pos >= 0:
                s_off = max(0, pos - max_chars // 3)
                e_off = min(len(body), s_off + max_chars)
                prefix = "..." if s_off > 0 else ""
                suffix = "..." if e_off < len(body) else ""
                return line_start, line_end, f"{prefix}{body[s_off:e_off]}{suffix}"
        return line_start, line_end, body[: max_chars - 3] + "..."

    if len(lines[hit_idx]) > max_chars:
        ln = lines[hit_idx]
        low_ln = ln.lower()
        pos = -1
        for t in terms:
            pos = low_ln.find(t)
            if pos >= 0:
                break
        s_off = max(0, pos - max_chars // 3) if pos >= 0 else 0
        e_off = min(len(ln), s_off + max_chars)
        prefix = "..." if s_off > 0 else ""
        suffix = "..." if e_off < len(ln) else ""
        abs_ln = line_start + hit_idx
        return abs_ln, abs_ln, f"{prefix}{ln[s_off:e_off]}{suffix}"

    lo = max(0, hit_idx - 2)
    hi = min(len(lines) - 1, hit_idx + 2)
    picked = lines[lo : hi + 1]
    while len("\n".join(picked)) > max_chars and (hi > hit_idx or lo < hit_idx):
        if (hi - hit_idx) >= (hit_idx - lo) and hi > hit_idx:
            hi -= 1
        elif lo < hit_idx:
            lo += 1
        picked = lines[lo : hi + 1]
    snip = "\n".join(picked)
    if len(snip) > max_chars:
        snip = snip[: max_chars - 3] + "..."
    return line_start + lo, line_start + hi, snip


def _resolve_disk_spill_file(raw_oid: str, project: str = "") -> Path | None:
    """Locate an on-disk spill log by path or out_id stem without importing core.runtime."""
    token = (raw_oid or "").strip()
    if not token:
        return None
    try:
        direct = Path(token).expanduser()
        if direct.is_file():
            return direct
    except OSError:
        pass
    rt_env = os.environ.get("FAST_HOST_RUNTIME_DIR", "").strip()
    rt_root = Path(rt_env).expanduser() if rt_env else Path(tempfile.gettempdir() if os.name == "nt" else "/tmp")
    spill_dir = rt_root / "fast-host-mcp-logs" / "spill"
    for name in (token, f"{token}.log"):
        cand = spill_dir / name
        try:
            if cand.is_file():
                return cand
        except OSError:
            pass
    proj_norm = _norm_project(project)
    if proj_norm:
        ws_root = Path.home() / "Workspaces"
        bases: list[Path] = []
        try:
            with _MEM_LOCK:
                conn = _connect()
                try:
                    reg = conn.execute(
                        "SELECT root_path FROM projects_registry WHERE slug = ? LIMIT 1",
                        (proj_norm,),
                    ).fetchone()
                finally:
                    conn.close()
            if reg and str(reg["root_path"]).strip():
                bases.append(Path(str(reg["root_path"])))
        except Exception:
            pass
        bases.extend(
            [
                ws_root / "projects" / proj_norm,
                ws_root / proj_norm,
                ws_root / "inbox" / proj_norm,
                ws_root / "ops" / proj_norm,
                ws_root / "links" / proj_norm,
            ]
        )
        for base in bases:
            for rel in (token, f".scratch/{token}", f".scratch/{token}.log"):
                cand = base / rel
                try:
                    if cand.is_file():
                        return cand
                except OSError:
                    pass
    return None


def _search_disk_text(
    out_id: str,
    path_str: str,
    content: str,
    pattern: str,
    limit: int,
) -> dict[str, Any]:
    """In-memory chunk fallback when a spill file exists on disk but SQLite indexing failed."""
    chunks = _chunk_spill_lines(content)
    pat = (pattern or "").strip()
    terms = [t.lower() for t in _WS_RE.split(pat) if t] if pat and pat != "*" else []
    hits: list[tuple[int, int, str]] = []
    for l_start, l_end, body in chunks:
        if not terms:
            hits.append((l_start, l_end, body))
            continue
        low = body.lower()
        if all(t in low for t in terms):
            hits.append((l_start, l_end, body))
    matches: list[dict[str, Any]] = []
    for l_start, l_end, body in hits[:limit]:
        s_ln, e_ln, snip = _build_spill_snippet(body, l_start, l_end, pat)
        matches.append(
            {
                "out_id": out_id,
                "path": path_str,
                "line_start": s_ln,
                "line_end": e_ln,
                "snippet": snip,
            }
        )
    return {
        "ok": True,
        "out_id": out_id,
        "pattern": pat,
        "matches": matches,
        "total": len(hits),
    }


def index_spill_output(
    out_id: str,
    path: str,
    content: str,
    project: str = "",
    label: str = "out",
    max_keep: int = _SPILL_MAX_KEEP_DEFAULT,
    max_age_seconds: float | None = None,
) -> int:
    """Chunk spilled output (~1,500 chars, line-aligned) into isolated SQLite FTS5 tables. Fail-silent."""
    global _SPILL_EVICTION_COUNT
    oid = (out_id or "").strip()
    if not oid or not content:
        return 0
    proj = _norm_project(project)
    lbl = (label or "out").strip() or "out"
    chunks = _chunk_spill_lines(content)
    if not chunks:
        return 0
    now = time.time()
    keep = int(max_keep or 0)
    eff_ttl = float(_SPILL_TTL_SECONDS if max_age_seconds is None else max_age_seconds)
    try:
        with _SPILL_LOCK:
            conn = _connect_spill()
            try:
                conn.execute(
                    "DELETE FROM spill_chunks_fts WHERE rowid IN (SELECT id FROM spill_chunks WHERE out_id = ?)",
                    (oid,),
                )
                conn.execute("DELETE FROM spill_chunks WHERE out_id = ?", (oid,))
                for idx, (l_start, l_end, body) in enumerate(chunks):
                    cur = conn.execute(
                        """
                        INSERT INTO spill_chunks(
                            out_id, path, project, label, chunk_idx, line_start, line_end, created_epoch, body
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (oid, str(path or ""), proj, lbl, idx, l_start, l_end, now, body),
                    )
                    cid = int(cur.lastrowid)
                    conn.execute(
                        """
                        INSERT INTO spill_chunks_fts(rowid, chunk_id, out_id, project, search_body)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (cid, cid, oid, proj, _cjk_tokenize(body)),
                    )
                if keep > 0 or eff_ttl > 0.0:
                    rows = conn.execute(
                        """
                        SELECT out_id, MAX(created_epoch) AS last_ep
                        FROM spill_chunks
                        GROUP BY out_id
                        ORDER BY last_ep DESC, MAX(id) DESC
                        """
                    ).fetchall()
                    cutoff = (now - eff_ttl) if eff_ttl > 0.0 else None
                    stale: list[str] = []
                    kept_count = 0
                    for r in rows:
                        cand_id = str(r["out_id"])
                        last_ep = float(r["last_ep"] or 0.0)
                        if cand_id != oid and cutoff is not None and last_ep < cutoff:
                            stale.append(cand_id)
                            continue
                        kept_count += 1
                        if keep > 0 and kept_count > keep and cand_id != oid:
                            stale.append(cand_id)
                    if stale:
                        for start in range(0, len(stale), 200):
                            batch = stale[start : start + 200]
                            ph = ",".join("?" for _ in batch)
                            conn.execute(
                                f"DELETE FROM spill_chunks_fts WHERE rowid IN (SELECT id FROM spill_chunks WHERE out_id IN ({ph}))",
                                batch,
                            )
                            conn.execute(f"DELETE FROM spill_chunks WHERE out_id IN ({ph})", batch)
                        conn.commit()
                        _SPILL_EVICTION_COUNT += len(stale)
                        every_n = max(1, int(_SPILL_VACUUM_EVERY_N or 100))
                        if _SPILL_EVICTION_COUNT >= every_n:
                            _SPILL_EVICTION_COUNT %= every_n
                            conn.execute("PRAGMA incremental_vacuum(64);")
                        return len(chunks)
                conn.commit()
                return len(chunks)
            finally:
                conn.close()
    except sqlite3.OperationalError as exc:
        _LOG.warning("index_spill_output operational error for out_id=%s: %s", oid, exc)
        return 0
    except Exception:
        return 0


def search_spill_output(
    pattern: str,
    out_id: str = "",
    project: str = "",
    limit: int = 8,
) -> dict[str, Any]:
    """Search indexed spilled outputs via isolated FTS5 + case-insensitive LIKE fallback + disk fallback."""
    pat = (pattern or "").strip()
    raw_oid = (out_id or "").strip()
    proj = _norm_project(project)
    lim = max(1, min(int(limit or 8), 50))

    disk_file: Path | None = None
    eff_oid = raw_oid
    if raw_oid:
        if any(sep in raw_oid for sep in ("/", "\\")) or raw_oid.endswith(".log"):
            disk_file = _resolve_disk_spill_file(raw_oid, proj)
            eff_oid = disk_file.stem if disk_file is not None else Path(raw_oid).stem

    # Ensure unindexed on-disk spill files are lazily indexed before querying.
    disk_text: str | None = None
    if raw_oid:
        indexed_already = False
        try:
            with _SPILL_LOCK:
                conn = _connect_spill()
                try:
                    row = conn.execute(
                        "SELECT 1 FROM spill_chunks WHERE out_id = ? OR path = ? LIMIT 1",
                        (eff_oid, raw_oid),
                    ).fetchone()
                    indexed_already = row is not None
                finally:
                    conn.close()
        except Exception:
            indexed_already = False

        if not indexed_already:
            if disk_file is None:
                disk_file = _resolve_disk_spill_file(raw_oid, proj)
            if disk_file is not None and disk_file.is_file():
                try:
                    if disk_file.stat().st_size <= _SPILL_MAX_DISK_READ_BYTES:
                        disk_text = disk_file.read_text(encoding="utf-8", errors="replace")
                        eff_oid = disk_file.stem
                        index_spill_output(eff_oid, str(disk_file), disk_text, project=proj)
                except OSError:
                    disk_text = None

    proj_candidates: list[str] = []
    if proj:
        proj_candidates.append(proj)
        leaf = Path(proj).name
        if leaf and leaf not in proj_candidates:
            proj_candidates.append(leaf)

    try:
        with _SPILL_LOCK:
            conn = _connect_spill()
            try:
                rows: list[sqlite3.Row] = []
                total = 0
                q = "" if pat == "*" else pat

                def _scope_clause(alias: str) -> tuple[str, list[Any]]:
                    parts: list[str] = []
                    params: list[Any] = []
                    if eff_oid:
                        parts.append(f"({alias}.out_id = ? OR {alias}.path = ?)")
                        params.extend([eff_oid, raw_oid])
                    elif proj_candidates:
                        if len(proj_candidates) == 1:
                            parts.append(f"{alias}.project = ?")
                            params.append(proj_candidates[0])
                        else:
                            parts.append(f"({alias}.project = ? OR {alias}.project = ?)")
                            params.extend(proj_candidates[:2])
                    return " AND ".join(parts), params

                scope_sql, scope_params = _scope_clause("c")

                if not q:
                    where_sql = f"WHERE {scope_sql}" if scope_sql else ""
                    cnt_row = conn.execute(f"SELECT COUNT(*) AS cnt FROM spill_chunks c {where_sql}", scope_params).fetchone()
                    total = int(cnt_row["cnt"]) if cnt_row else 0
                    order_sql = "c.chunk_idx ASC" if eff_oid else "c.created_epoch DESC, c.chunk_idx ASC"
                    rows = conn.execute(
                        f"""
                        SELECT c.out_id, c.path, c.line_start, c.line_end, c.body
                        FROM spill_chunks c
                        {where_sql}
                        ORDER BY {order_sql}
                        LIMIT ?
                        """,
                        [*scope_params, lim],
                    ).fetchall()
                else:
                    fts_q = _build_fts_query(q)
                    if fts_q:
                        try:
                            where_parts = ["spill_chunks_fts MATCH ?"]
                            params: list[Any] = [fts_q]
                            if scope_sql:
                                where_parts.append(scope_sql)
                                params.extend(scope_params)
                            where_sql = " AND ".join(where_parts)
                            cnt_row = conn.execute(
                                f"""
                                SELECT COUNT(*) AS cnt
                                FROM spill_chunks_fts f
                                JOIN spill_chunks c ON c.id = f.rowid
                                WHERE {where_sql}
                                """,
                                params,
                            ).fetchone()
                            total = int(cnt_row["cnt"]) if cnt_row else 0
                            if total > 0:
                                rows = conn.execute(
                                    f"""
                                    SELECT c.out_id, c.path, c.line_start, c.line_end, c.body
                                    FROM spill_chunks_fts f
                                    JOIN spill_chunks c ON c.id = f.rowid
                                    WHERE {where_sql}
                                    ORDER BY bm25(spill_chunks_fts), c.created_epoch DESC, c.chunk_idx ASC
                                    LIMIT ?
                                    """,
                                    [*params, lim],
                                ).fetchall()
                        except sqlite3.OperationalError:
                            rows = []
                            total = 0

                    if not rows:
                        terms = [t.lower() for t in _WS_RE.split(q) if t]
                        where_parts = []
                        params = []
                        if scope_sql:
                            where_parts.append(scope_sql)
                            params.extend(scope_params)
                        for term in terms:
                            where_parts.append("LOWER(c.body) LIKE ? ESCAPE '\\'")
                            params.append(f"%{_escape_like(term)}%")
                        where_sql = " AND ".join(where_parts) if where_parts else "1=1"
                        cnt_row = conn.execute(
                            f"SELECT COUNT(*) AS cnt FROM spill_chunks c WHERE {where_sql}",
                            params,
                        ).fetchone()
                        total = int(cnt_row["cnt"]) if cnt_row else 0
                        if total > 0:
                            rows = conn.execute(
                                f"""
                                SELECT c.out_id, c.path, c.line_start, c.line_end, c.body
                                FROM spill_chunks c
                                WHERE {where_sql}
                                ORDER BY c.created_epoch DESC, c.chunk_idx ASC
                                LIMIT ?
                                """,
                                [*params, lim],
                            ).fetchall()

                matches: list[dict[str, Any]] = []
                for r in rows:
                    s_ln, e_ln, snip = _build_spill_snippet(
                        str(r["body"]),
                        int(r["line_start"]),
                        int(r["line_end"]),
                        q,
                    )
                    matches.append(
                        {
                            "out_id": str(r["out_id"]),
                            "path": str(r["path"]),
                            "line_start": s_ln,
                            "line_end": e_ln,
                            "snippet": snip,
                        }
                    )
                return {
                    "ok": True,
                    "out_id": eff_oid,
                    "pattern": pat,
                    "matches": matches,
                    "total": total,
                }
            finally:
                conn.close()
    except Exception:
        if disk_text is not None and disk_file is not None:
            return _search_disk_text(eff_oid, str(disk_file), disk_text, pat, lim)
        return {
            "ok": True,
            "out_id": eff_oid,
            "pattern": pat,
            "matches": [],
            "total": 0,
        }
