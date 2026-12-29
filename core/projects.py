"""Unified project registry, active project state, fuzzy resolution, and per-project todos.

Backed by the shared SQLite database in core/memory.py (memory_index.db) so all state
automatically inherits WAL concurrency and FAST_HOST_MEMORY_DB / HOME test isolation.
Never imports core.runtime or core.workspace at module load time to preserve test isolation.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import quote

from core.memory import _MEM_LOCK, _connect, _norm_project, get_memory_db_path

_PROJECT_MARKERS = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "Makefile",
    "GNUmakefile",
    "Package.swift",
    "AGENTS.md",
    "CLAUDE.md",
    "PROJECT.md",
)
_REAL_CODE_MARKERS = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "Makefile",
    "GNUmakefile",
    "Package.swift",
    "AGENTS.md",
    "CLAUDE.md",
)
_SCAFFOLD_ALLOWED = frozenset({"src", "assets", "outputs", ".scratch", "PROJECT.md", ".DS_Store"})
_SCAFFOLD_SUBDIRS = ("src", "assets", "outputs")
_INSTRUCTIONS_PRIORITY = (".fast-host.json", "AGENTS.md", "CLAUDE.md", "PROJECT.md")
_VALID_TODO_STATUSES = frozenset({"pending", "in_progress", "done", "blocked"})
_ALNUM_RE = re.compile(r"[^a-z0-9]+")


class ProjectFuzzyMatchError(ValueError):
    """Raised when auto-creating a project would create a ghost folder close to an existing registered project."""

    def __init__(self, slug: str, suggestions: list[str]) -> None:
        self.slug = slug
        self.suggestions = list(suggestions)
        super().__init__(
            f"Refusing to auto-create '{slug}': close registered project match exists ({', '.join(self.suggestions)})."
        )


def _get_workspaces_root() -> Path:
    """Resolve Workspaces root dynamically from current HOME (honoring core.runtime when aligned)."""
    cur_home = Path.home()
    rt = sys.modules.get("core.runtime")
    if rt is not None:
        ws = getattr(rt, "WORKSPACES_ROOT", None)
        if isinstance(ws, Path):
            try:
                if ws.resolve().is_relative_to(cur_home.resolve()):
                    return ws
            except OSError:
                pass
    return cur_home / "Workspaces"


def _parse_meta(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _alnum_norm(text: str) -> str:
    return _ALNUM_RE.sub("", (text or "").lower())


def _is_distinct_suffixed_name(query_low: str, cand_low: str) -> bool:
    """Return True if query intentionally extends candidate with a delimiter + multi-char word suffix (e.g. -v2, _two)."""
    for sep in ("-", "_", "/"):
        prefix = cand_low + sep
        if query_low.startswith(prefix):
            tail = query_low[len(prefix) :]
            if len(_alnum_norm(tail)) >= 2:
                return True
    return False


def _notify_active_project_change(slug: str | None, root_path: str = "", source: str = "mcp") -> None:
    """Reset _project_context TTL (scoped to root_path when given) and emit a global event if core.workspace is already loaded."""
    ws_mod = sys.modules.get("core.workspace")
    if ws_mod is None:
        return
    try:
        ws_mod.reset_project_context_ttl(proj_dir=root_path or None)
    except TypeError:
        try:
            ws_mod.reset_project_context_ttl()
        except Exception:
            pass
    except Exception:
        pass
    try:
        if slug:
            ws_mod._push_project_event(
                "__global__",
                "active_project_changed",
                f"Active project switched to '{slug}' ({root_path})",
                audit=True,
                slug=slug,
                root_path=root_path,
                source=source,
            )
        else:
            ws_mod._push_project_event(
                "__global__",
                "active_project_cleared",
                "Active project cleared",
                audit=True,
                source=source,
            )
    except Exception:
        pass


def get_scan_roots() -> list[Path]:
    """Dynamically compute project scan roots at runtime (never frozen at import)."""
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            key = str(p.expanduser().resolve())
        except OSError:
            key = str(p.expanduser())
        if key not in seen:
            seen.add(key)
            roots.append(p.expanduser())

    env_raw = os.environ.get("FAST_HOST_SCAN_ROOTS", "").strip()
    if env_raw:
        parts = env_raw.split(os.pathsep)
        if len(parts) == 1 and "," in env_raw:
            parts = env_raw.split(",")
        for raw in parts:
            item = raw.strip()
            if item:
                _add(Path(item))
        return roots

    home = Path.home()
    ws_root = _get_workspaces_root()
    _add(home / "Projects")
    _add(ws_root / "projects")
    _add(ws_root / "links")
    if os.name == "nt":
        win_repos = home / "source" / "repos"
        if win_repos.is_dir():
            _add(win_repos)

    # Merge any user-persisted extra scan_roots from workspace_state
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT value FROM workspace_state WHERE key = 'scan_roots' LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
        if row and row["value"]:
            extra = json.loads(str(row["value"]))
            if isinstance(extra, list):
                for item in extra:
                    if isinstance(item, str) and item.strip():
                        _add(Path(item.strip()))
    except Exception:
        pass

    return roots


def detect_stack(proj_dir: Path) -> str:
    """Detect a compact stack label for a project directory."""
    try:
        if not proj_dir or not proj_dir.is_dir():
            return ""
        if (
            (proj_dir / "pyproject.toml").is_file()
            or (proj_dir / "setup.py").is_file()
            or (proj_dir / "requirements.txt").is_file()
        ):
            if (proj_dir / "uv.lock").is_file():
                return "python-uv"
            return "python"
        if (proj_dir / "package.json").is_file():
            if (proj_dir / "pnpm-lock.yaml").is_file():
                return "node-pnpm"
            return "node"
        if (proj_dir / "Cargo.toml").is_file():
            return "rust"
        if (proj_dir / "go.mod").is_file():
            return "go"
        if (proj_dir / "Package.swift").is_file():
            return "swift"
        try:
            with os.scandir(proj_dir) as it:
                for ent in it:
                    low = ent.name.lower()
                    if low.endswith((".csproj", ".sln", ".fsproj")):
                        return "dotnet"
        except OSError:
            pass
        if (proj_dir / "Makefile").is_file() or (proj_dir / "GNUmakefile").is_file():
            return "make"
    except OSError:
        pass
    return ""


def resolve_git_worktree_dirs(proj_dir: Path) -> tuple[Path | None, Path | None]:
    """Return (git_dir, common_dir) for a git repo or worktree, or (None, None) if not a git repo."""
    try:
        rp = proj_dir.resolve()
        dot_git = rp / ".git"
        if dot_git.is_dir():
            gd = dot_git.resolve()
            return gd, gd
        if dot_git.is_file():
            txt = dot_git.read_text(encoding="utf-8", errors="replace")
            gitdir_raw = ""
            for ln in txt.splitlines():
                if ln.lower().startswith("gitdir:"):
                    gitdir_raw = ln.split(":", 1)[1].strip()
                    break
            if not gitdir_raw:
                return None, None
            gd_cand = Path(gitdir_raw)
            gd = gd_cand.resolve() if gd_cand.is_absolute() else (rp / gd_cand).resolve()
            if not gd.is_dir():
                return None, None
            cd_file = gd / "commondir"
            if cd_file.is_file():
                cd_raw = cd_file.read_text(encoding="utf-8", errors="replace").strip()
                if cd_raw:
                    cd_cand = Path(cd_raw)
                    cd = cd_cand.resolve() if cd_cand.is_absolute() else (gd / cd_cand).resolve()
                    if cd.is_dir():
                        return gd, cd
            return gd, gd
    except OSError:
        pass
    return None, None


def detect_git_info(proj_dir: Path) -> dict[str, Any]:
    """Return {is_git, branch, worktree_of} using fast HEAD inspection and shutil.which('git')."""
    empty = {"is_git": False, "branch": "", "worktree_of": ""}
    if not proj_dir or not proj_dir.is_dir():
        return empty
    git_dir, common_dir = resolve_git_worktree_dirs(proj_dir)
    if git_dir is None or common_dir is None:
        return empty

    worktree_of = ""
    if git_dir != common_dir:
        worktree_of = str(common_dir.parent if common_dir.name == ".git" else common_dir)

    branch = ""
    head_file = git_dir / "HEAD"
    try:
        if head_file.is_file():
            head_txt = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if head_txt.startswith("ref: refs/heads/"):
                branch = head_txt[len("ref: refs/heads/") :].strip()
    except OSError:
        pass

    if not branch:
        git_bin = shutil.which("git")
        if git_bin:
            try:
                gp = subprocess.run(
                    [git_bin, "-C", str(proj_dir), "rev-parse", "--abbrev-ref", "HEAD"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=1.5,
                    stdin=subprocess.DEVNULL,
                )
                if gp.returncode == 0:
                    b = (gp.stdout or "").strip()
                    if b == "HEAD":
                        gp2 = subprocess.run(
                            [git_bin, "-C", str(proj_dir), "rev-parse", "--short", "HEAD"],
                            capture_output=True,
                            text=True,
                            errors="replace",
                            timeout=1.5,
                            stdin=subprocess.DEVNULL,
                        )
                        if gp2.returncode == 0 and gp2.stdout.strip():
                            b = f"detached@{gp2.stdout.strip()}"
                    branch = b
            except Exception:
                pass

    return {"is_git": True, "branch": branch, "worktree_of": worktree_of}


def ensure_scratch_git_excluded(proj_dir: Path) -> bool:
    """For external git repos outside WORKSPACES_ROOT, safely append .scratch/ to git info/exclude."""
    try:
        if not proj_dir or not proj_dir.is_dir():
            return False
        rp = proj_dir.resolve()
        ws_root = _get_workspaces_root().resolve()
        try:
            if rp == ws_root or rp.is_relative_to(ws_root):
                return False
        except OSError:
            pass
        _, common_dir = resolve_git_worktree_dirs(rp)
        if common_dir is None:
            return False
        exclude_path = common_dir / "info" / "exclude"
        existing = ""
        if exclude_path.is_file():
            existing = exclude_path.read_text(encoding="utf-8", errors="replace")
            for ln in existing.splitlines():
                if ln.strip() in (".scratch", ".scratch/", "/.scratch", "/.scratch/"):
                    return False
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with exclude_path.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}# fast-host-mcp scratch/checkpoints\n.scratch/\n")
        return True
    except OSError:
        return False


def discover_project_instructions(proj_dir: Path, max_excerpt: int = 280) -> tuple[str, str]:
    """Auto-discover project instructions in priority order: .fast-host.json -> AGENTS.md -> CLAUDE.md -> PROJECT.md."""
    if not proj_dir or not proj_dir.is_dir():
        return "", ""
    for fname in _INSTRUCTIONS_PRIORITY:
        fp = proj_dir / fname
        if not fp.is_file():
            continue
        try:
            raw = fp.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not raw:
            continue
        if fname == ".fast-host.json":
            try:
                cfg = json.loads(raw)
                if isinstance(cfg, dict):
                    parts: list[str] = []
                    for key in ("description", "instructions", "notes"):
                        val = cfg.get(key)
                        if isinstance(val, str) and val.strip():
                            parts.append(val.strip())
                    verify = cfg.get("verify")
                    if isinstance(verify, dict) and verify:
                        vkeys = ",".join(sorted(str(k) for k in verify.keys()))
                        parts.append(f"verify=[{vkeys}]")
                    excerpt = " | ".join(parts) if parts else json.dumps(cfg, ensure_ascii=False, separators=(",", ":"))
                else:
                    excerpt = raw
            except Exception:
                excerpt = raw
        else:
            lines = [ln.rstrip() for ln in raw.splitlines() if ln.strip()]
            excerpt = "\n".join(lines)
        if len(excerpt) > max_excerpt:
            excerpt = excerpt[: max(16, max_excerpt - 3)] + "..."
        return fname, excerpt
    return "", ""


def _is_empty_skeleton(proj_dir: Path) -> bool:
    """Return True if a workspace directory only contains default empty scaffold / .scratch and zero user files."""
    try:
        for marker in _REAL_CODE_MARKERS:
            if (proj_dir / marker).exists():
                return False
        entries = list(os.scandir(proj_dir))
        if not entries:
            return True
        for ent in entries:
            if ent.name not in _SCAFFOLD_ALLOWED:
                return False
        for sub in _SCAFFOLD_SUBDIRS:
            sd = proj_dir / sub
            if sd.is_dir():
                with os.scandir(sd) as it:
                    for child in it:
                        if child.name != ".DS_Store":
                            return False
        return True
    except OSError:
        return False


def _has_project_marker(proj_dir: Path, source: str) -> bool:
    for marker in _PROJECT_MARKERS:
        try:
            if (proj_dir / marker).exists():
                return True
        except OSError:
            continue
    if source == "workspace":
        try:
            if (proj_dir / ".scratch").is_dir():
                return True
        except OSError:
            pass
    return False


def _source_for_scan_root(root: Path, ws_root: Path) -> str:
    try:
        rr = root.resolve()
        wr = ws_root.resolve()
        if rr == (wr / "projects"):
            return "workspace"
        if rr == (wr / "links"):
            return "linked"
        if rr == (wr / "inbox"):
            return "inbox"
        if rr == (wr / "ops"):
            return "ops"
    except OSError:
        pass
    return "scanned"


def _unique_slug(base_slug: str, source: str, taken_slugs: set[str]) -> str:
    cand = base_slug
    if cand not in taken_slugs:
        return cand
    alt = f"{base_slug}-{source}"
    if alt not in taken_slugs:
        return alt
    idx = 2
    while f"{base_slug}-{idx}" in taken_slugs:
        idx += 1
    return f"{base_slug}-{idx}"


def scan_projects(extra_root: str | Path | None = None) -> dict[str, Any]:
    """Fast 1-level os.scandir indexing projects across scan_roots (or extra_root)."""
    ws_root = _get_workspaces_root()
    if extra_root is not None and str(extra_root).strip():
        scan_list = [Path(str(extra_root).strip()).expanduser()]
    else:
        scan_list = get_scan_roots()

    now = time.time()
    discovered: list[dict[str, Any]] = []
    seen_real_paths: set[str] = set()

    for root in scan_list:
        if not root.is_dir():
            continue
        source = _source_for_scan_root(root, ws_root)
        try:
            with os.scandir(root) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for ent in entries:
            name = ent.name
            if not name or name.startswith("."):
                continue
            try:
                if not ent.is_dir(follow_symlinks=True):
                    continue
                real_p = Path(ent.path).resolve()
            except OSError:
                continue
            rp_str = str(real_p)
            if rp_str in seen_real_paths:
                # Deduplicates symlink aliases (e.g. lowercase symlinks in links/ pointing to projects/)
                continue
            if not _has_project_marker(real_p, source):
                continue
            seen_real_paths.add(rp_str)
            stack = detect_stack(real_p)
            git_info = detect_git_info(real_p)
            is_skel = _is_empty_skeleton(real_p)
            base_slug = f"{source}/{name}" if source in ("inbox", "ops") else name
            discovered.append(
                {
                    "base_slug": base_slug,
                    "display_name": real_p.name,
                    "root_path": rp_str,
                    "source": source,
                    "stack": stack,
                    "git_branch": git_info["branch"],
                    "worktree_of": git_info["worktree_of"],
                    "scan_root": str(root),
                    "is_empty_skeleton": is_skel,
                }
            )

    added = 0
    updated = 0
    empty_skeletons: list[str] = []

    with _MEM_LOCK:
        conn = _connect()
        try:
            existing_rows = conn.execute(
                "SELECT slug, root_path, source, meta_json FROM projects_registry"
            ).fetchall()
            by_path: dict[str, sqlite3.Row] = {str(r["root_path"]): r for r in existing_rows}
            taken_slugs: set[str] = {str(r["slug"]) for r in existing_rows}

            for item in discovered:
                rp_str = item["root_path"]
                prev = by_path.get(rp_str)
                if prev is not None:
                    slug = str(prev["slug"])
                    meta = _parse_meta(prev["meta_json"])
                    meta["scan_root"] = item["scan_root"]
                    meta["worktree_of"] = item["worktree_of"]
                    meta["is_empty_skeleton"] = bool(item["is_empty_skeleton"])
                    conn.execute(
                        """
                        UPDATE projects_registry
                        SET stack = ?, git_branch = ?, meta_json = ?
                        WHERE slug = ?
                        """,
                        (
                            item["stack"],
                            item["git_branch"],
                            json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                            slug,
                        ),
                    )
                    updated += 1
                    if item["is_empty_skeleton"]:
                        empty_skeletons.append(slug)
                else:
                    slug = _unique_slug(item["base_slug"], item["source"], taken_slugs)
                    taken_slugs.add(slug)
                    meta = {
                        "scan_root": item["scan_root"],
                        "worktree_of": item["worktree_of"],
                        "is_empty_skeleton": bool(item["is_empty_skeleton"]),
                        "recent_files": [],
                    }
                    conn.execute(
                        """
                        INSERT INTO projects_registry(
                            slug, root_path, source, display_name, stack, git_branch,
                            pinned, archived, last_used_epoch, created_epoch, meta_json
                        ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?)
                        """,
                        (
                            slug,
                            rp_str,
                            item["source"],
                            item["display_name"],
                            item["stack"],
                            item["git_branch"],
                            now,
                            json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                        ),
                    )
                    added += 1
                    if item["is_empty_skeleton"]:
                        empty_skeletons.append(slug)

            if extra_root is None or not str(extra_root).strip():
                conn.execute(
                    """
                    INSERT INTO workspace_state(key, value, updated_epoch)
                    VALUES ('last_scan_epoch', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                    """,
                    (str(now), now),
                )
            total_row = conn.execute("SELECT COUNT(*) AS cnt FROM projects_registry").fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            conn.commit()
        finally:
            conn.close()

    return {
        "ok": True,
        "added": added,
        "updated": updated,
        "total": total,
        "empty_skeletons": sorted(empty_skeletons),
    }


def _ensure_initial_scan_if_never_scanned() -> None:
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                scanned = conn.execute(
                    "SELECT 1 FROM workspace_state WHERE key = 'last_scan_epoch' LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
        if scanned is None:
            scan_projects()
    except Exception:
        pass


def _hydrate_project_row(
    row: sqlite3.Row,
    *,
    active_slug: str | None = None,
    open_todos: int = 0,
) -> dict[str, Any]:
    slug = str(row["slug"])
    root_path = str(row["root_path"])
    meta = _parse_meta(row["meta_json"])
    recent = meta.get("recent_files")
    recent_files = [str(x) for x in recent[:5]] if isinstance(recent, list) else []
    return {
        "slug": slug,
        "root_path": root_path,
        "source": str(row["source"]),
        "display_name": str(row["display_name"] or slug),
        "stack": str(row["stack"] or ""),
        "git_branch": str(row["git_branch"] or ""),
        "worktree_of": str(meta.get("worktree_of") or ""),
        "pinned": bool(row["pinned"]),
        "archived": bool(row["archived"]),
        "active": bool(active_slug and slug == active_slug),
        "exists": Path(root_path).is_dir(),
        "is_empty_skeleton": bool(meta.get("is_empty_skeleton", False)),
        "last_used_epoch": float(row["last_used_epoch"] or 0.0),
        "created_epoch": float(row["created_epoch"] or 0.0),
        "open_todos": int(open_todos),
        "last_verify": meta.get("last_verify"),
        "recent_files": recent_files,
        "meta": meta,
    }


def _get_open_todo_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT project, COUNT(*) AS cnt FROM project_todos WHERE status != 'done' GROUP BY project"
    ).fetchall()
    return {str(r["project"]): int(r["cnt"]) for r in rows}


def get_active_project_slug() -> str | None:
    """Return the active project slug from workspace_state (or None if unset)."""
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT value FROM workspace_state WHERE key = 'active_project' LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
        if row and str(row["value"]).strip():
            return str(row["value"]).strip()
    except Exception:
        pass
    return None


def get_project(slug: str, *, exact_only: bool = False) -> dict[str, Any] | None:
    """Look up a registered project by slug (exact first, optional case-insensitive fallback)."""
    raw = (slug or "").strip().strip("/")
    if not raw:
        return None
    norm = _norm_project(raw)
    with _MEM_LOCK:
        conn = _connect()
        try:
            act_row = conn.execute(
                "SELECT value FROM workspace_state WHERE key = 'active_project' LIMIT 1"
            ).fetchone()
            active_slug = str(act_row["value"]).strip() if (act_row and act_row["value"]) else None
            row = conn.execute(
                "SELECT * FROM projects_registry WHERE slug = ? OR slug = ? LIMIT 1",
                (raw, norm),
            ).fetchone()
            if row is None and not exact_only:
                row = conn.execute(
                    "SELECT * FROM projects_registry WHERE LOWER(slug) = LOWER(?) OR LOWER(slug) = LOWER(?) LIMIT 1",
                    (raw, norm),
                ).fetchone()
            if row is None:
                return None
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM project_todos WHERE project = ? AND status != 'done'",
                (str(row["slug"]),),
            ).fetchone()
            open_cnt = int(cnt_row["cnt"]) if cnt_row else 0
            return _hydrate_project_row(row, active_slug=active_slug, open_todos=open_cnt)
        finally:
            conn.close()


def list_projects(query: str = "", include_archived: bool = False) -> dict[str, Any]:
    """List registered projects sorted by (active, pinned, last_used, slug)."""
    _ensure_initial_scan_if_never_scanned()
    q = (query or "").strip().lower()
    with _MEM_LOCK:
        conn = _connect()
        try:
            act_row = conn.execute(
                "SELECT value FROM workspace_state WHERE key = 'active_project' LIMIT 1"
            ).fetchone()
            active_slug = str(act_row["value"]).strip() if (act_row and act_row["value"]) else None
            rows = conn.execute("SELECT * FROM projects_registry").fetchall()
            todo_counts = _get_open_todo_counts(conn)
        finally:
            conn.close()

    items: list[dict[str, Any]] = []
    active_valid: str | None = None
    for r in rows:
        item = _hydrate_project_row(r, active_slug=active_slug, open_todos=todo_counts.get(str(r["slug"]), 0))
        if item["slug"] == active_slug and item["exists"]:
            active_valid = active_slug
        if not include_archived and item["archived"]:
            continue
        if q:
            hay = " ".join(
                (item["slug"], item["display_name"], item["root_path"], item["stack"], item["git_branch"])
            ).lower()
            if q not in hay:
                continue
        item.pop("meta", None)
        items.append(item)

    items.sort(
        key=lambda x: (
            not x["pinned"],
            not x["active"],
            -float(x["last_used_epoch"]),
            x["slug"].lower(),
        )
    )
    return {
        "ok": True,
        "active_project": active_valid,
        "count": len(items),
        "projects": items,
    }


def link_project(path: str | Path, slug: str = "") -> dict[str, Any]:
    """Register an existing local directory in projects_registry (refuses / and $HOME)."""
    raw_path = str(path or "").strip()
    if not raw_path:
        return {"ok": False, "code": "invalid_project_path", "error": "path is required for link_project."}
    try:
        rp = Path(raw_path).expanduser().resolve()
    except OSError as exc:
        return {"ok": False, "code": "invalid_project_path", "error": f"Cannot resolve path: {exc}"}
    if not rp.is_dir():
        return {"ok": False, "code": "path_not_found", "error": f"Directory does not exist: {rp}"}

    home_resolved = Path.home().resolve()
    ws_resolved = _get_workspaces_root().resolve()
    if rp == rp.parent or rp == home_resolved or rp == ws_resolved:
        return {
            "ok": False,
            "code": "invalid_project_path",
            "error": f"Refusing to register broad root directory as a project: {rp}",
        }

    req_slug = _norm_project(slug) if (slug or "").strip() else rp.name
    if not req_slug or ".." in Path(req_slug).parts or req_slug.startswith("/"):
        return {"ok": False, "code": "invalid_slug", "error": f"Invalid project slug: {slug!r}"}

    stack = detect_stack(rp)
    git_info = detect_git_info(rp)
    ensure_scratch_git_excluded(rp)
    is_skel = _is_empty_skeleton(rp)
    now = time.time()
    rp_str = str(rp)

    with _MEM_LOCK:
        conn = _connect()
        try:
            existing_by_path = conn.execute(
                "SELECT slug, meta_json FROM projects_registry WHERE root_path = ? LIMIT 1",
                (rp_str,),
            ).fetchone()
            existing_by_slug = conn.execute(
                "SELECT slug, root_path FROM projects_registry WHERE slug = ? LIMIT 1",
                (req_slug,),
            ).fetchone()

            if existing_by_slug is not None and str(existing_by_slug["root_path"]) != rp_str:
                return {
                    "ok": False,
                    "code": "slug_conflict",
                    "error": f"Slug '{req_slug}' is already registered to {existing_by_slug['root_path']}. Pass a different slug.",
                }

            if existing_by_path is not None:
                old_slug = str(existing_by_path["slug"])
                final_slug = req_slug if (slug or "").strip() else old_slug
                meta = _parse_meta(existing_by_path["meta_json"])
                meta["worktree_of"] = git_info["worktree_of"]
                meta["is_empty_skeleton"] = is_skel
                if final_slug != old_slug:
                    conn.execute(
                        """
                        UPDATE projects_registry
                        SET slug = ?, source = 'linked', stack = ?, git_branch = ?,
                            archived = 0, last_used_epoch = ?, meta_json = ?
                        WHERE root_path = ?
                        """,
                        (
                            final_slug,
                            stack,
                            git_info["branch"],
                            now,
                            json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                            rp_str,
                        ),
                    )
                    _ensure_conv_projects_table(conn)
                    conn.execute(
                        "UPDATE conv_projects SET project_slug = ? WHERE project_slug = ?",
                        (final_slug, old_slug),
                    )
                    conn.execute(
                        "UPDATE workspace_state SET value = ?, updated_epoch = ? WHERE key IN ('active_project', 'sidebar_selected_project') AND value = ?",
                        (final_slug, now, old_slug),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE projects_registry
                        SET source = 'linked', stack = ?, git_branch = ?,
                            archived = 0, last_used_epoch = ?, meta_json = ?
                        WHERE slug = ?
                        """,
                        (
                            stack,
                            git_info["branch"],
                            now,
                            json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                            final_slug,
                        ),
                    )
            else:
                final_slug = req_slug
                meta = {
                    "worktree_of": git_info["worktree_of"],
                    "is_empty_skeleton": is_skel,
                    "recent_files": [],
                }
                conn.execute(
                    """
                    INSERT INTO projects_registry(
                        slug, root_path, source, display_name, stack, git_branch,
                        pinned, archived, last_used_epoch, created_epoch, meta_json
                    ) VALUES (?, ?, 'linked', ?, ?, ?, 0, 0, ?, ?, ?)
                    """,
                    (
                        final_slug,
                        rp_str,
                        rp.name,
                        stack,
                        git_info["branch"],
                        now,
                        now,
                        json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    return {
        "ok": True,
        "slug": final_slug,
        "root_path": rp_str,
        "source": "linked",
        "stack": stack,
        "git_branch": git_info["branch"],
        "worktree_of": git_info["worktree_of"],
    }


def unlink_project(slug: str) -> dict[str, Any]:
    """Remove a project entry from projects_registry without deleting files on disk."""
    rec = get_project(slug)
    if rec is None:
        return {"ok": False, "code": "project_not_found", "error": f"Registered project not found: {slug}"}
    target_slug = rec["slug"]
    cleared_active = False
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            conn.execute("DELETE FROM projects_registry WHERE slug = ?", (target_slug,))
            conn.execute("DELETE FROM conv_projects WHERE project_slug = ?", (target_slug,))
            conn.execute(
                "DELETE FROM workspace_state WHERE key = 'sidebar_selected_project' AND value = ?",
                (target_slug,),
            )
            cur = conn.execute(
                "DELETE FROM workspace_state WHERE key = 'active_project' AND value = ?",
                (target_slug,),
            )
            cleared_active = cur.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    if cleared_active:
        _notify_active_project_change(None)
    return {
        "ok": True,
        "unlinked": target_slug,
        "root_path": rec["root_path"],
        "cleared_active": cleared_active,
    }


def _pick_fallback_project_row(conn: sqlite3.Connection) -> tuple[str | None, str]:
    """Choose the most recent remaining non-archived project (with existing dir), else None."""
    rows = conn.execute(
        """
        SELECT slug, root_path, archived
        FROM projects_registry
        ORDER BY archived ASC, pinned DESC, last_used_epoch DESC, slug ASC
        """
    ).fetchall()
    for rr in rows:
        if not bool(rr["archived"]) and os.path.isdir(str(rr["root_path"])):
            return str(rr["slug"]), str(rr["root_path"])
    for rr in rows:
        if os.path.isdir(str(rr["root_path"])):
            return str(rr["slug"]), str(rr["root_path"])
    if rows:
        return str(rows[0]["slug"]), str(rows[0]["root_path"])
    return None, ""


def delete_project(slug: str) -> dict[str, Any]:
    """Remove a project row (and its SQLite metadata/todos/bindings) from the DB only. NEVER touches disk files."""
    rec = get_project(slug)
    if rec is None:
        return {"ok": False, "code": "project_not_found", "error": f"Registered project not found: {slug}"}
    target_slug = str(rec["slug"])
    now = time.time()
    active_changed = False
    new_active: str | None = None
    new_sidebar: str | None = None
    fallback_root = ""
    remaining_count = 0

    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            ws_rows = conn.execute(
                "SELECT key, value FROM workspace_state WHERE key IN ('active_project', 'sidebar_selected_project')"
            ).fetchall()
            ws = {str(r["key"]): str(r["value"] or "").strip() for r in ws_rows}
            cur_active = ws.get("active_project") or None
            cur_sidebar = ws.get("sidebar_selected_project") or None

            conn.execute("DELETE FROM projects_registry WHERE slug = ?", (target_slug,))
            conn.execute("DELETE FROM conv_projects WHERE project_slug = ?", (target_slug,))
            conn.execute("DELETE FROM project_todos WHERE project = ?", (target_slug,))
            conn.execute(
                """
                INSERT OR IGNORE INTO workspace_state(key, value, updated_epoch)
                VALUES ('last_scan_epoch', ?, ?)
                """,
                (str(now), now),
            )

            fallback_slug, fallback_root = _pick_fallback_project_row(conn)
            rem_row = conn.execute("SELECT COUNT(*) AS cnt FROM projects_registry").fetchone()
            remaining_count = int(rem_row["cnt"]) if rem_row else 0

            new_active = cur_active
            if cur_active == target_slug:
                active_changed = True
                if fallback_slug:
                    conn.execute(
                        """
                        INSERT INTO workspace_state(key, value, updated_epoch)
                        VALUES ('active_project', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                        """,
                        (fallback_slug, now),
                    )
                    new_active = fallback_slug
                else:
                    conn.execute("DELETE FROM workspace_state WHERE key = 'active_project'")
                    new_active = None

            new_sidebar = cur_sidebar
            if cur_sidebar == target_slug:
                if fallback_slug:
                    conn.execute(
                        """
                        INSERT INTO workspace_state(key, value, updated_epoch)
                        VALUES ('sidebar_selected_project', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                        """,
                        (fallback_slug, now),
                    )
                    new_sidebar = fallback_slug
                else:
                    conn.execute("DELETE FROM workspace_state WHERE key = 'sidebar_selected_project'")
                    new_sidebar = None

            conn.commit()
        finally:
            conn.close()

    _invalidate_catalog_title_index()
    if active_changed:
        _notify_active_project_change(new_active, fallback_root if new_active else "", source="overlay")

    return {
        "ok": True,
        "deleted": target_slug,
        "slug": target_slug,
        "root_path": str(rec["root_path"]),
        "active_project": new_active,
        "selected_project": new_sidebar,
        "active_changed": active_changed,
        "remaining_count": remaining_count,
    }


def prune_empty_projects() -> dict[str, Any]:
    """Delete all projects from SQLite that have 0 active conversations (after alias/ghost reconcile). DB-only; never touches disk."""
    now = time.time()
    deleted_slugs: list[str] = []
    remaining_projects: list[dict[str, Any]] = []
    active_changed = False
    new_active: str | None = None
    new_sidebar: str | None = None
    fallback_root = ""

    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            reconcile_conv_aliases_and_ghosts(conn)

            ws_rows = conn.execute(
                "SELECT key, value FROM workspace_state WHERE key IN ('active_project', 'sidebar_selected_project')"
            ).fetchall()
            ws = {str(r["key"]): str(r["value"] or "").strip() for r in ws_rows}
            cur_active = ws.get("active_project") or None
            cur_sidebar = ws.get("sidebar_selected_project") or None

            cnt_rows = conn.execute(
                """
                SELECT project_slug, COUNT(*) AS cnt
                FROM conv_projects
                WHERE is_deleted = 0
                  AND conv_id != ?
                GROUP BY project_slug
                """,
                (PENDING_NEW_CHAT_CONV_ID,),
            ).fetchall()
            chat_counts = {str(r["project_slug"]): int(r["cnt"]) for r in cnt_rows if int(r["cnt"]) > 0}

            all_projs = conn.execute(
                "SELECT slug, display_name, root_path, pinned, last_used_epoch FROM projects_registry"
            ).fetchall()
            kept_set: set[str] = set()
            for r in all_projs:
                pslug = str(r["slug"])
                cnt = chat_counts.get(pslug, 0)
                is_pinned = bool(r["pinned"])
                if cnt <= 0 and not is_pinned:
                    deleted_slugs.append(pslug)
                else:
                    kept_set.add(pslug)
                    remaining_projects.append(
                        {
                            "slug": pslug,
                            "display_name": str(r["display_name"] or pslug),
                            "root_path": str(r["root_path"]),
                            "chat_count": cnt,
                            "last_used_epoch": float(r["last_used_epoch"] or 0.0),
                        }
                    )

            for pslug in deleted_slugs:
                conn.execute("DELETE FROM projects_registry WHERE slug = ?", (pslug,))
                conn.execute("DELETE FROM conv_projects WHERE project_slug = ?", (pslug,))
                conn.execute("DELETE FROM project_todos WHERE project = ?", (pslug,))

            conn.execute(
                """
                INSERT OR IGNORE INTO workspace_state(key, value, updated_epoch)
                VALUES ('last_scan_epoch', ?, ?)
                """,
                (str(now), now),
            )

            fallback_slug, fallback_root = _pick_fallback_project_row(conn)

            new_active = cur_active
            if cur_active and cur_active not in kept_set:
                active_changed = True
                if fallback_slug:
                    conn.execute(
                        """
                        INSERT INTO workspace_state(key, value, updated_epoch)
                        VALUES ('active_project', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                        """,
                        (fallback_slug, now),
                    )
                    new_active = fallback_slug
                else:
                    conn.execute("DELETE FROM workspace_state WHERE key = 'active_project'")
                    new_active = None

            new_sidebar = cur_sidebar
            if cur_sidebar and cur_sidebar not in kept_set:
                if fallback_slug:
                    conn.execute(
                        """
                        INSERT INTO workspace_state(key, value, updated_epoch)
                        VALUES ('sidebar_selected_project', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                        """,
                        (fallback_slug, now),
                    )
                    new_sidebar = fallback_slug
                else:
                    conn.execute("DELETE FROM workspace_state WHERE key = 'sidebar_selected_project'")
                    new_sidebar = None

            conn.commit()
        finally:
            conn.close()

    deleted_slugs.sort(key=str.lower)
    remaining_projects.sort(key=lambda x: (-int(x["chat_count"]), -float(x["last_used_epoch"]), str(x["slug"]).lower()))
    for item in remaining_projects:
        item.pop("last_used_epoch", None)

    _invalidate_catalog_title_index()
    if active_changed:
        _notify_active_project_change(new_active, fallback_root if new_active else "", source="overlay")

    return {
        "ok": True,
        "deleted_slugs": deleted_slugs,
        "deleted_count": len(deleted_slugs),
        "remaining_projects": remaining_projects,
        "remaining_count": len(remaining_projects),
        "active_project": new_active,
        "selected_project": new_sidebar,
        "active_changed": active_changed,
    }


def _is_system_temp_path(p: Path) -> bool:
    """Return True if path resides under a system temp directory (/tmp, /private/tmp, /private/var/folders, tempfile.gettempdir())."""
    try:
        rp = p.resolve()
    except OSError:
        rp = p
    roots: list[Path] = []
    seen: set[str] = set()
    for raw in ("/tmp", "/private/tmp", "/private/var/folders", "/var/folders", tempfile.gettempdir()):
        if not raw:
            continue
        cand = Path(raw)
        s = str(cand)
        if s not in seen:
            seen.add(s)
            roots.append(cand)
        try:
            rv = cand.resolve()
            rs = str(rv)
            if rs not in seen:
                seen.add(rs)
                roots.append(rv)
        except OSError:
            pass
    for root in roots:
        if rp == root or rp.is_relative_to(root):
            return True
    return False


def _is_isolated_temp_workspace(rp: Path) -> bool:
    """True only when BOTH HOME and memory_index.db are isolated in temp and rp lives inside that temp HOME."""
    try:
        home_rp = Path.home().resolve()
        db_rp = get_memory_db_path().resolve()
    except OSError:
        return False
    return _is_system_temp_path(home_rp) and _is_system_temp_path(db_rp) and rp.is_relative_to(home_rp)


def register_workspace_dir(
    proj_dir: Path,
    slug: str,
    source: str = "workspace",
    *,
    allow_temp: bool = False,
) -> None:
    """Upsert a workspace project directory into projects_registry (fail-silent helper).

    Rejects system temporary directories by default unless `allow_temp=True`.
    """
    try:
        rp = proj_dir.resolve()
        if not rp.is_dir():
            return
        if not allow_temp and _is_system_temp_path(rp):
            return
        clean_slug = _norm_project(slug) or rp.name
        now = time.time()
        stack = detect_stack(rp)
        git_info = detect_git_info(rp)
        is_skel = _is_empty_skeleton(rp)
        rp_str = str(rp)
        with _MEM_LOCK:
            conn = _connect()
            try:
                existing = conn.execute(
                    "SELECT slug, meta_json FROM projects_registry WHERE root_path = ? OR slug = ? LIMIT 1",
                    (rp_str, clean_slug),
                ).fetchone()
                if existing is not None:
                    if str(existing["slug"]) == clean_slug:
                        meta = _parse_meta(existing["meta_json"])
                        meta["is_empty_skeleton"] = is_skel
                        conn.execute(
                            "UPDATE projects_registry SET stack = ?, git_branch = ?, last_used_epoch = ?, meta_json = ? WHERE slug = ?",
                            (
                                stack,
                                git_info["branch"],
                                now,
                                json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                                clean_slug,
                            ),
                        )
                        conn.commit()
                    return
                meta = {
                    "worktree_of": git_info["worktree_of"],
                    "is_empty_skeleton": is_skel,
                    "recent_files": [],
                }
                conn.execute(
                    """
                    INSERT OR IGNORE INTO projects_registry(
                        slug, root_path, source, display_name, stack, git_branch,
                        pinned, archived, last_used_epoch, created_epoch, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                    """,
                    (
                        clean_slug,
                        rp_str,
                        source,
                        rp.name,
                        stack,
                        git_info["branch"],
                        now,
                        now,
                        json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass


def create_project(slug: str, description: str = "") -> dict[str, Any]:
    """Create a new workspace project under WORKSPACES_ROOT and register it in projects_registry."""
    raw = (slug or "").strip().strip("/")
    if not raw or ".." in Path(raw).parts or raw.startswith("/"):
        return {"ok": False, "code": "invalid_slug", "error": f"Invalid project slug: {slug!r}"}
    ws_root = _get_workspaces_root()
    if raw.startswith("inbox/"):
        clean_slug = raw
        target = ws_root / clean_slug
        source = "inbox"
        subdirs = ("outputs", ".scratch")
    else:
        clean_slug = _norm_project(raw)
        if not clean_slug or "/" in clean_slug:
            return {"ok": False, "code": "invalid_slug", "error": f"Invalid project slug: {slug!r}"}
        target = ws_root / "projects" / clean_slug
        source = "workspace"
        subdirs = ("src", "assets", "outputs", ".scratch")

    existed = target.exists()
    for sub in ("projects", "ops", "inbox", "links"):
        (ws_root / sub).mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    for d in subdirs:
        (target / d).mkdir(exist_ok=True)

    pmd = target / "PROJECT.md"
    if source == "workspace" and not pmd.exists():
        desc_line = f"\n{description.strip()}\n" if (description or "").strip() else ""
        pmd.write_text(
            f"# {clean_slug}\n{desc_line}\n- Created: {time.strftime('%Y-%m-%d %H:%M:%S')}\n- Layout: `src/` | `assets/` | `outputs/` | `.scratch/`\n",
            encoding="utf-8",
        )

    rp = target.resolve()
    register_workspace_dir(rp, clean_slug, source=source, allow_temp=_is_isolated_temp_workspace(rp))
    rec = get_project(clean_slug) or {}
    return {
        "ok": True,
        "slug": clean_slug,
        "root_path": str(rp),
        "created": not existed,
        "source": source,
        "stack": rec.get("stack", ""),
        "git_branch": rec.get("git_branch", ""),
    }


def pin_project(slug: str, pinned: bool = True) -> dict[str, Any]:
    """Pin or unpin a registered project."""
    rec = get_project(slug)
    if rec is None:
        return {"ok": False, "code": "project_not_found", "error": f"Registered project not found: {slug}"}
    target_slug = rec["slug"]
    with _MEM_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE projects_registry SET pinned = ? WHERE slug = ?",
                (1 if pinned else 0, target_slug),
            )
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "slug": target_slug, "pinned": bool(pinned)}


def archive_project(slug: str, archived: bool = True) -> dict[str, Any]:
    """Archive or unarchive a registered project (clears active_project if archiving the active one)."""
    rec = get_project(slug)
    if rec is None:
        return {"ok": False, "code": "project_not_found", "error": f"Registered project not found: {slug}"}
    target_slug = rec["slug"]
    cleared_active = False
    with _MEM_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE projects_registry SET archived = ? WHERE slug = ?",
                (1 if archived else 0, target_slug),
            )
            if archived:
                conn.execute(
                    "DELETE FROM workspace_state WHERE key = 'sidebar_selected_project' AND value = ?",
                    (target_slug,),
                )
                cur = conn.execute(
                    "DELETE FROM workspace_state WHERE key = 'active_project' AND value = ?",
                    (target_slug,),
                )
                cleared_active = cur.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    if cleared_active:
        _notify_active_project_change(None)
    return {"ok": True, "slug": target_slug, "archived": bool(archived), "cleared_active": cleared_active}


def touch_project(
    slug: str,
    recent_file: str | None = None,
    last_verify: dict[str, Any] | str | None = None,
    *,
    min_interval_sec: float = 0.0,
) -> bool:
    """Update last_used_epoch (throttled when min_interval_sec > 0 and metadata unchanged) and optionally record metadata."""
    raw = (slug or "").strip().strip("/")
    if not raw:
        return False
    norm = _norm_project(raw)
    now = time.time()
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT slug, meta_json, last_used_epoch FROM projects_registry WHERE slug = ? OR slug = ? LIMIT 1",
                    (raw, norm),
                ).fetchone()
                if row is None:
                    return False
                target_slug = str(row["slug"])
                prev_epoch = float(row["last_used_epoch"] or 0.0)
                meta = _parse_meta(row["meta_json"])
                meta_changed = False
                if recent_file and str(recent_file).strip():
                    rf = str(recent_file).strip()
                    prev = meta.get("recent_files")
                    files = [str(x) for x in prev if str(x) != rf] if isinstance(prev, list) else []
                    files.insert(0, rf)
                    meta["recent_files"] = files[:10]
                    meta_changed = True
                if last_verify is not None:
                    if isinstance(last_verify, dict):
                        meta["last_verify"] = {
                            "ok": bool(last_verify.get("ok", False)),
                            "kind": str(last_verify.get("kind", "")),
                            "summary": str(last_verify.get("summary", ""))[:200],
                            "ts": time.strftime("%H:%M:%S", time.localtime(now)),
                        }
                    else:
                        meta["last_verify"] = str(last_verify)[:200]
                    meta_changed = True
                if not meta_changed and min_interval_sec > 0.0 and (now - prev_epoch) < min_interval_sec:
                    return True
                if meta_changed:
                    conn.execute(
                        "UPDATE projects_registry SET last_used_epoch = ?, meta_json = ? WHERE slug = ?",
                        (now, json.dumps(meta, ensure_ascii=False, separators=(",", ":")), target_slug),
                    )
                else:
                    conn.execute(
                        "UPDATE projects_registry SET last_used_epoch = ? WHERE slug = ?",
                        (now, target_slug),
                    )
                conn.commit()
                return True
            finally:
                conn.close()
    except Exception:
        return False


def _score_candidate(q_low: str, q_alnum: str, slug: str, *, allow_substring_boost: bool = True) -> float:
    s_low = slug.lower()
    if s_low == q_low:
        return 1.0
    s_alnum = _alnum_norm(slug)
    if q_alnum and s_alnum == q_alnum:
        return 0.98
    ratio_raw = SequenceMatcher(None, q_low, s_low).ratio()
    ratio_alnum = SequenceMatcher(None, q_alnum, s_alnum).ratio() if (q_alnum and s_alnum) else 0.0
    score = max(ratio_raw, ratio_alnum)
    if allow_substring_boost:
        if len(q_low) >= 3 and s_low.startswith(q_low):
            score = max(score, 0.90)
        elif len(q_low) >= 4 and q_low in s_low:
            coverage = len(q_low) / max(1, len(s_low))
            score = max(score, 0.84 if coverage >= 0.45 else 0.72)
    return round(score, 4)


def _match_rows(
    q_raw: str,
    q_norm: str,
    rows: list[sqlite3.Row],
    *,
    active_slug: str | None,
    todo_counts: dict[str, int],
    fuzzy_threshold: float,
) -> dict[str, Any]:
    hydrated = [
        _hydrate_project_row(r, active_slug=active_slug, open_todos=todo_counts.get(str(r["slug"]), 0))
        for r in rows
    ]
    existing = [p for p in hydrated if p["exists"]]
    pool = existing if existing else hydrated

    # 1. Exact slug match
    for p in pool:
        if p["slug"] in (q_raw, q_norm):
            return {
                "ok": True,
                "match_type": "exact",
                "project": p,
                "score": 1.0,
                "ambiguous": False,
                "candidates": [],
                "suggestions": [],
            }

    # 2. Case-insensitive slug match
    q_low = q_norm.lower()
    ci_hits = [p for p in pool if p["slug"].lower() == q_low]
    if len(ci_hits) == 1:
        return {
            "ok": True,
            "match_type": "case_insensitive",
            "project": ci_hits[0],
            "score": 1.0,
            "ambiguous": False,
            "candidates": [],
            "suggestions": [],
        }

    # 3. Normalized separator match (e.g. fast_host_mcp -> fast-host-mcp)
    q_alnum = _alnum_norm(q_norm)
    if q_alnum:
        norm_hits = [p for p in pool if _alnum_norm(p["slug"]) == q_alnum]
        if len(norm_hits) == 1:
            return {
                "ok": True,
                "match_type": "normalized",
                "project": norm_hits[0],
                "score": 0.98,
                "ambiguous": False,
                "candidates": [],
                "suggestions": [],
            }

    # 4. Prefix match (unambiguous when query >= 3 chars)
    if len(q_low) >= 3:
        pref_hits = [p for p in pool if p["slug"].lower().startswith(q_low) and not p["archived"]]
        if len(pref_hits) == 1:
            return {
                "ok": True,
                "match_type": "prefix",
                "project": pref_hits[0],
                "score": 0.90,
                "ambiguous": False,
                "candidates": [],
                "suggestions": [],
            }

    # 5. Ranked fuzzy SequenceMatcher scoring
    scored: list[tuple[float, dict[str, Any]]] = []
    for p in pool:
        sc = _score_candidate(q_low, q_alnum, p["slug"])
        if sc >= 0.45:
            scored.append((sc, p))
    scored.sort(
        key=lambda pair: (
            -pair[0],
            pair[1]["archived"],
            not pair[1]["pinned"],
            -pair[1]["last_used_epoch"],
            pair[1]["slug"].lower(),
        )
    )
    top5 = [
        {
            "slug": p["slug"],
            "root_path": p["root_path"],
            "score": sc,
            "stack": p["stack"],
            "git_branch": p["git_branch"],
        }
        for sc, p in scored[:5]
    ]
    suggestions = [c["slug"] for c in top5]

    if scored:
        top_sc, top_p = scored[0]
        second_sc = scored[1][0] if len(scored) > 1 else 0.0
        if top_sc >= fuzzy_threshold and (len(scored) == 1 or (top_sc - second_sc) >= 0.06):
            return {
                "ok": True,
                "match_type": "fuzzy",
                "project": top_p,
                "score": top_sc,
                "ambiguous": False,
                "candidates": top5,
                "suggestions": suggestions,
            }
        return {
            "ok": False,
            "match_type": "none",
            "project": None,
            "score": top_sc,
            "ambiguous": top_sc >= fuzzy_threshold,
            "candidates": top5,
            "suggestions": suggestions,
        }

    return {
        "ok": False,
        "match_type": "none",
        "project": None,
        "score": 0.0,
        "ambiguous": False,
        "candidates": [],
        "suggestions": [],
    }


def resolve_registered_project(
    slug_or_query: str,
    *,
    allow_lazy_scan: bool = True,
    fuzzy_threshold: float = 0.80,
) -> dict[str, Any]:
    """Resolve a project slug/query via exact -> case-insensitive -> lazy scan -> normalized/prefix/fuzzy."""
    q_raw = (slug_or_query or "").strip().strip("/")
    q_norm = _norm_project(q_raw)
    if not q_norm:
        return {
            "ok": False,
            "match_type": "none",
            "project": None,
            "score": 0.0,
            "ambiguous": False,
            "candidates": [],
            "suggestions": [],
        }

    def _load() -> tuple[list[sqlite3.Row], str | None, dict[str, int]]:
        with _MEM_LOCK:
            conn = _connect()
            try:
                act_row = conn.execute(
                    "SELECT value FROM workspace_state WHERE key = 'active_project' LIMIT 1"
                ).fetchone()
                act = str(act_row["value"]).strip() if (act_row and act_row["value"]) else None
                rows = conn.execute("SELECT * FROM projects_registry").fetchall()
                counts = _get_open_todo_counts(conn)
                return rows, act, counts
            finally:
                conn.close()

    rows, act, counts = _load()
    res = _match_rows(
        q_raw,
        q_norm,
        rows,
        active_slug=act,
        todo_counts=counts,
        fuzzy_threshold=fuzzy_threshold,
    )
    if res["match_type"] in ("exact", "case_insensitive"):
        return res

    if allow_lazy_scan:
        scan_projects()
        rows2, act2, counts2 = _load()
        res2 = _match_rows(
            q_raw,
            q_norm,
            rows2,
            active_slug=act2,
            todo_counts=counts2,
            fuzzy_threshold=fuzzy_threshold,
        )
        return res2

    return res


def find_close_ghost_matches(slug: str, threshold: float = 0.78) -> list[str]:
    """Return close registered project slugs that should block auto-creating a ghost typo folder."""
    q_norm = _norm_project((slug or "").strip().strip("/"))
    if not q_norm or q_norm.startswith("inbox/"):
        return []
    q_low = q_norm.lower()
    q_alnum = _alnum_norm(q_norm)
    with _MEM_LOCK:
        conn = _connect()
        try:
            rows = conn.execute("SELECT slug, root_path, archived, pinned, last_used_epoch FROM projects_registry").fetchall()
        finally:
            conn.close()

    scored: list[tuple[float, str]] = []
    for r in rows:
        cand = str(r["slug"])
        if not Path(str(r["root_path"])).is_dir():
            continue
        if bool(r["archived"]):
            continue
        cand_low = cand.lower()
        if cand_low == q_low:
            continue
        if _is_distinct_suffixed_name(q_low, cand_low):
            continue
        sc = _score_candidate(q_low, q_alnum, cand, allow_substring_boost=False)
        if sc >= threshold:
            scored.append((sc, cand))
    scored.sort(key=lambda pair: (-pair[0], pair[1].lower()))
    return [c for _, c in scored[:5]]


def get_active_project() -> dict[str, Any] | None:
    """Return the active project record from workspace_state if set and existing on disk, else None."""
    slug = get_active_project_slug()
    if not slug:
        return None
    rec = get_project(slug)
    if rec is None or not rec.get("exists"):
        return None
    return rec


def set_active_project(slug: str, source: str = "mcp") -> dict[str, Any]:
    """Select active project (exact or unambiguous fuzzy match), refresh metadata, reset TTL, and emit event."""
    if not (slug or "").strip():
        return {"ok": False, "code": "invalid_slug", "error": "slug is required to select an active project."}
    res = resolve_registered_project(slug, allow_lazy_scan=True, fuzzy_threshold=0.80)
    matched = res.get("project")
    if not res.get("ok") or matched is None:
        return {
            "ok": False,
            "code": "project_not_found",
            "error": (
                f"Ambiguous or unknown project '{slug}'."
                if res.get("ambiguous")
                else f"Project '{slug}' not found in registry."
            ),
            "ambiguous": bool(res.get("ambiguous", False)),
            "candidates": res.get("candidates", []),
            "suggestions": res.get("suggestions", []),
        }

    rp = Path(str(matched["root_path"]))
    if not rp.is_dir():
        return {
            "ok": False,
            "code": "project_path_missing",
            "error": f"Registered project directory no longer exists: {rp}",
            "slug": matched["slug"],
        }

    target_slug = str(matched["slug"])
    stack = detect_stack(rp)
    git_info = detect_git_info(rp)
    ensure_scratch_git_excluded(rp)
    now = time.time()

    active_changed = True
    with _MEM_LOCK:
        conn = _connect()
        try:
            prev_row = conn.execute(
                "SELECT value FROM workspace_state WHERE key = 'active_project' LIMIT 1"
            ).fetchone()
            prev_active = str(prev_row["value"] or "").strip() if prev_row else ""
            active_changed = prev_active != target_slug
            row = conn.execute("SELECT meta_json, last_used_epoch FROM projects_registry WHERE slug = ?", (target_slug,)).fetchone()
            meta = _parse_meta(row["meta_json"] if row else "{}")
            prev_epoch = float(row["last_used_epoch"] or 0.0) if row else 0.0
            meta["worktree_of"] = git_info["worktree_of"]
            eff_epoch = now if (active_changed or (now - prev_epoch) >= 30.0) else prev_epoch
            conn.execute(
                """
                UPDATE projects_registry
                SET stack = ?, git_branch = ?, last_used_epoch = ?, meta_json = ?
                WHERE slug = ?
                """,
                (
                    stack,
                    git_info["branch"],
                    eff_epoch,
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                    target_slug,
                ),
            )
            if active_changed:
                conn.execute(
                    """
                    INSERT INTO workspace_state(key, value, updated_epoch)
                    VALUES ('active_project', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                    """,
                    (target_slug, now),
                )
                conn.execute(
                    """
                    INSERT INTO workspace_state(key, value, updated_epoch)
                    VALUES ('active_source', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                    """,
                    (str(source or "mcp"), now),
                )
                if str(source or "mcp") in ("dashboard", "overlay", "mcp"):
                    conn.execute(
                        """
                        UPDATE workspace_state
                        SET value = ?, updated_epoch = ?
                        WHERE key = 'sidebar_selected_project' AND value != ''
                        """,
                        (target_slug, now),
                    )
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM project_todos WHERE project = ? AND status != 'done'",
                (target_slug,),
            ).fetchone()
            open_todos = int(cnt_row["cnt"]) if cnt_row else 0
            conn.commit()
        finally:
            conn.close()

    if active_changed:
        _notify_active_project_change(target_slug, str(rp.resolve()), source=source)
    instr_file, _ = discover_project_instructions(rp)
    return {
        "ok": True,
        "active_project": target_slug,
        "match_type": res.get("match_type", "exact"),
        "project_dir": str(rp.resolve()),
        "stack": stack,
        "git_branch": git_info["branch"],
        "worktree_of": git_info["worktree_of"],
        "instructions_file": instr_file,
        "open_todos": open_todos,
    }


def clear_active_project(source: str = "mcp") -> dict[str, Any]:
    """Clear the active project pointer in workspace_state."""
    changed = False
    with _MEM_LOCK:
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM workspace_state WHERE key = 'active_project'")
            changed = cur.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    if changed:
        _notify_active_project_change(None, source=source)
    return {"ok": True, "active_project": None, "cleared": changed}


def _parse_todo_ids(raw: str) -> list[int]:
    ids: list[int] = []
    for part in re.split(r"[,\s]+", (raw or "").strip()):
        tok = part.strip().lstrip("#")
        if not tok:
            continue
        if not tok.isdigit():
            raise ValueError(f"Invalid todo id: {part!r}")
        ids.append(int(tok))
    return ids


def _parse_priority(raw: Any, default: int = 1) -> int:
    if isinstance(raw, int) and raw in (0, 1, 2):
        return raw
    s = str(raw or "").strip().lower()
    if s in ("0", "high", "p0", "urgent"):
        return 0
    if s in ("2", "low", "p2"):
        return 2
    if s in ("1", "normal", "medium", "p1"):
        return 1
    return default


def _todo_counts(conn: sqlite3.Connection, proj: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM project_todos WHERE project = ? GROUP BY status",
        (proj,),
    ).fetchall()
    counts = {"pending": 0, "in_progress": 0, "blocked": 0, "done": 0}
    for r in rows:
        st = str(r["status"])
        if st in counts:
            counts[st] = int(r["cnt"])
    open_cnt = counts["pending"] + counts["in_progress"] + counts["blocked"]
    return {
        "total": open_cnt + counts["done"],
        "open_count": open_cnt,
        "in_progress_count": counts["in_progress"],
        "pending_count": counts["pending"],
        "blocked_count": counts["blocked"],
        "done_count": counts["done"],
    }


def _fetch_todos(conn: sqlite3.Connection, proj: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, title, status, priority, notes, created_epoch, updated_epoch
        FROM project_todos
        WHERE project = ?
        ORDER BY
            CASE status
                WHEN 'in_progress' THEN 0
                WHEN 'pending' THEN 1
                WHEN 'blocked' THEN 2
                ELSE 3
            END,
            priority ASC,
            id ASC
        """,
        (proj,),
    ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "title": str(r["title"]),
            "status": str(r["status"]),
            "priority": int(r["priority"]),
            "notes": str(r["notes"] or ""),
            "updated_epoch": float(r["updated_epoch"]),
        }
        for r in rows
    ]


def get_project_todos_summary(slug: str, max_open: int = 5) -> dict[str, Any]:
    """Return compact open todos + done count for _project_context injection."""
    proj = _norm_project(slug)
    if not proj:
        return {"open": [], "open_count": 0, "done_count": 0}
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                counts = _todo_counts(conn, proj)
                rows = conn.execute(
                    """
                    SELECT id, title, status, priority
                    FROM project_todos
                    WHERE project = ? AND status != 'done'
                    ORDER BY
                        CASE status
                            WHEN 'in_progress' THEN 0
                            WHEN 'pending' THEN 1
                            ELSE 2
                        END,
                        priority ASC,
                        id ASC
                    LIMIT ?
                    """,
                    (proj, max(1, int(max_open))),
                ).fetchall()
            finally:
                conn.close()
        return {
            "open": [
                {
                    "id": int(r["id"]),
                    "status": str(r["status"]),
                    "title": str(r["title"])[:80],
                }
                for r in rows
            ],
            "open_count": counts["open_count"],
            "done_count": counts["done_count"],
        }
    except Exception:
        return {"open": [], "open_count": 0, "done_count": 0}


def todo_op(slug: str, sub: str, content: str = "", target: str = "") -> dict[str, Any]:
    """Per-project Todo CRUD on project_todos (list/set/add/start/done/block/remove/clear)."""
    proj = _norm_project(slug)
    if not proj:
        return {"ok": False, "code": "project_required", "error": "Project slug is required for todo operations."}
    action = (sub or "list").strip().lower()
    now = time.time()

    if action == "list":
        with _MEM_LOCK:
            conn = _connect()
            try:
                todos = _fetch_todos(conn, proj)
                counts = _todo_counts(conn, proj)
            finally:
                conn.close()
        return {"ok": True, "project": proj, **counts, "todos": todos}

    if action == "set":
        raw = (content or "").strip()
        if not raw:
            return {"ok": False, "code": "invalid_todos", "error": "content must be a JSON array of todo items for set."}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return {"ok": False, "code": "invalid_todos", "error": f"Invalid JSON array for todo set: {exc}"}
        if not isinstance(parsed, list):
            return {"ok": False, "code": "invalid_todos", "error": "content must be a JSON array for todo set."}
        normalized: list[tuple[str, str, int, str]] = []
        for idx, item in enumerate(parsed):
            if isinstance(item, str):
                title = item.strip()
                if not title:
                    continue
                normalized.append((title, "pending", 1, ""))
            elif isinstance(item, dict):
                title = str(item.get("title") or item.get("content") or item.get("text") or "").strip()
                if not title:
                    return {"ok": False, "code": "invalid_todos", "error": f"Todo item #{idx} is missing a title."}
                st = str(item.get("status") or "pending").strip().lower()
                if st not in _VALID_TODO_STATUSES:
                    st = "pending"
                prio = _parse_priority(item.get("priority"), default=1)
                notes = str(item.get("notes") or "").strip()
                normalized.append((title, st, prio, notes))
            else:
                return {"ok": False, "code": "invalid_todos", "error": f"Todo item #{idx} must be a string or object."}
        with _MEM_LOCK:
            conn = _connect()
            try:
                conn.execute("DELETE FROM project_todos WHERE project = ?", (proj,))
                for title, st, prio, notes in normalized:
                    conn.execute(
                        """
                        INSERT INTO project_todos(project, title, status, priority, notes, created_epoch, updated_epoch)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (proj, title, st, prio, notes, now, now),
                    )
                conn.commit()
                todos = _fetch_todos(conn, proj)
                counts = _todo_counts(conn, proj)
            finally:
                conn.close()
        return {"ok": True, "project": proj, "action": "set", **counts, "todos": todos}

    if action == "add":
        title = (content or "").strip()
        if not title:
            return {"ok": False, "code": "invalid_todo", "error": "content (todo title) is required for add."}
        tgt = (target or "").strip()
        prio = 1
        notes = ""
        if tgt:
            low_t = tgt.lower()
            if low_t in ("0", "high", "p0", "urgent", "1", "normal", "medium", "p1", "2", "low", "p2"):
                prio = _parse_priority(low_t, default=1)
            else:
                notes = tgt
        with _MEM_LOCK:
            conn = _connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO project_todos(project, title, status, priority, notes, created_epoch, updated_epoch)
                    VALUES (?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (proj, title, prio, notes, now, now),
                )
                tid = int(cur.lastrowid)
                conn.commit()
                counts = _todo_counts(conn, proj)
            finally:
                conn.close()
        return {
            "ok": True,
            "project": proj,
            "action": "add",
            "id": tid,
            "todo": {"id": tid, "title": title, "status": "pending", "priority": prio, "notes": notes},
            **counts,
        }

    status_map = {
        "start": "in_progress",
        "in_progress": "in_progress",
        "done": "done",
        "complete": "done",
        "block": "blocked",
        "blocked": "blocked",
        "pending": "pending",
        "reopen": "pending",
    }
    if action in status_map:
        new_status = status_map[action]
        try:
            ids = _parse_todo_ids(target)
        except ValueError as exc:
            return {"ok": False, "code": "invalid_todo_id", "error": str(exc)}
        if not ids:
            return {"ok": False, "code": "invalid_todo_id", "error": f"target todo id(s) required for {action}."}
        note_update = (content or "").strip()
        ph = ",".join("?" for _ in ids)
        with _MEM_LOCK:
            conn = _connect()
            try:
                matched_rows = conn.execute(
                    f"SELECT id FROM project_todos WHERE project = ? AND id IN ({ph})",
                    [proj, *ids],
                ).fetchall()
                matched_ids = [int(r["id"]) for r in matched_rows]
                if not matched_ids:
                    return {
                        "ok": False,
                        "code": "todo_not_found",
                        "error": f"No matching todo id(s) {ids} in project '{proj}'.",
                    }
                mph = ",".join("?" for _ in matched_ids)
                if note_update:
                    conn.execute(
                        f"UPDATE project_todos SET status = ?, notes = ?, updated_epoch = ? WHERE project = ? AND id IN ({mph})",
                        [new_status, note_update, now, proj, *matched_ids],
                    )
                else:
                    conn.execute(
                        f"UPDATE project_todos SET status = ?, updated_epoch = ? WHERE project = ? AND id IN ({mph})",
                        [new_status, now, proj, *matched_ids],
                    )
                conn.commit()
                counts = _todo_counts(conn, proj)
            finally:
                conn.close()
        return {
            "ok": True,
            "project": proj,
            "action": action,
            "status": new_status,
            "updated_ids": matched_ids,
            "updated_count": len(matched_ids),
            **counts,
        }

    if action in ("remove", "delete", "rm"):
        try:
            ids = _parse_todo_ids(target)
        except ValueError as exc:
            return {"ok": False, "code": "invalid_todo_id", "error": str(exc)}
        if not ids:
            return {"ok": False, "code": "invalid_todo_id", "error": "target todo id(s) required for remove."}
        ph = ",".join("?" for _ in ids)
        with _MEM_LOCK:
            conn = _connect()
            try:
                matched_rows = conn.execute(
                    f"SELECT id FROM project_todos WHERE project = ? AND id IN ({ph})",
                    [proj, *ids],
                ).fetchall()
                matched_ids = [int(r["id"]) for r in matched_rows]
                if not matched_ids:
                    return {
                        "ok": False,
                        "code": "todo_not_found",
                        "error": f"No matching todo id(s) {ids} in project '{proj}'.",
                    }
                mph = ",".join("?" for _ in matched_ids)
                conn.execute(
                    f"DELETE FROM project_todos WHERE project = ? AND id IN ({mph})",
                    [proj, *matched_ids],
                )
                conn.commit()
                counts = _todo_counts(conn, proj)
            finally:
                conn.close()
        return {
            "ok": True,
            "project": proj,
            "action": "remove",
            "removed_ids": matched_ids,
            "removed_count": len(matched_ids),
            **counts,
        }

    if action == "clear":
        mode = (target or content or "done").strip().lower()
        if mode not in ("done", "all"):
            return {"ok": False, "code": "invalid_clear_mode", "error": "clear target must be 'done' or 'all'."}
        with _MEM_LOCK:
            conn = _connect()
            try:
                if mode == "all":
                    cur = conn.execute("DELETE FROM project_todos WHERE project = ?", (proj,))
                else:
                    cur = conn.execute("DELETE FROM project_todos WHERE project = ? AND status = 'done'", (proj,))
                cleared = int(cur.rowcount)
                conn.commit()
                counts = _todo_counts(conn, proj)
            finally:
                conn.close()
        return {
            "ok": True,
            "project": proj,
            "action": "clear",
            "mode": mode,
            "cleared_count": cleared,
            **counts,
        }

    return {
        "ok": False,
        "code": "invalid_todo_action",
        "error": f"Unknown todo subcommand: {sub!r}. Use list|set|add|start|done|block|remove|clear.",
    }


def is_registered_project_root(path: Path) -> bool:
    """Return True if path resolves to any registered project root or scan root (for trash root guard)."""
    try:
        rp = path.resolve()
        rp_str = str(rp)
    except OSError:
        return False
    try:
        for sr in get_scan_roots():
            try:
                if rp == sr.resolve():
                    return True
            except OSError:
                continue
        with _MEM_LOCK:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT 1 FROM projects_registry WHERE root_path = ? LIMIT 1",
                    (rp_str,),
                ).fetchone()
                return row is not None
            finally:
                conn.close()
    except Exception:
        return False


PENDING_NEW_CHAT_CONV_ID = "__pending_new_chat__"
_VALID_TITLE_SOURCES = frozenset({"manual", "catalog", "fallback", ""})
_TITLE_SOURCE_RANK = {"": 0, "fallback": 1, "catalog": 2, "manual": 3}
_RAW_CONV_ID_RE = re.compile(r"^c_[0-9a-f]{8,}$", re.IGNORECASE)
_GHOST_MIN_AGE_SECONDS = 120.0

_CHATINFO_LOCK = threading.Lock()
_CHATINFO_CACHE_SIG: tuple[str, int, int, int, int] | None = None
_CHATINFO_NEG_UNTIL: float = 0.0
_CHATINFO_NEG_PATH: str = ""
_CHATINFO_CACHE_DATA: dict[str, Any] = {
    "readable": False,
    "row_count": 0,
    "uuid_to_robin": {},
    "robin_to_uuid": {},
    "live_ids": frozenset(),
}

_GIT_CACHE_LOCK = threading.Lock()
_GIT_BRANCH_TTL = 5.0
_GIT_DIRTY_TTL = 25.0
_GIT_BRANCH_CACHE: dict[str, tuple[float, str]] = {}
_GIT_DIRTY_CACHE: dict[str, tuple[float, int | None]] = {}
_GIT_DIRTY_INFLIGHT: set[str] = set()
_GIT_DIRTY_POOL: ThreadPoolExecutor | None = None

_CATALOG_TITLE_INDEX_LOCK = threading.Lock()
_CATALOG_TITLE_INDEX_TTL = 2.0
_CATALOG_TITLE_INDEX_CACHE: tuple[str, float, list[dict[str, Any]]] | None = None


_LEADING_MENTION_STRIP_RE = re.compile(r"^(?:@(?:host|win-host|online)(?:\s+|$))+", re.IGNORECASE)
_LEADING_PROJECT_HEADER_RE = re.compile(r"^\[Project:[^\]]*(?:\]|$)\s*", re.IGNORECASE)
_LEADING_SWARM_HEADER_RE = re.compile(r"^\[Swarm:[^\]]*(?:\]|$)\s*", re.IGNORECASE)


def _clean_conv_title(title: Any) -> str:
    if title is None:
        return ""
    cleaned = str(title).replace("\r", " ").replace("\n", " ").strip()
    while cleaned:
        updated = _LEADING_MENTION_STRIP_RE.sub("", cleaned)
        updated = _LEADING_PROJECT_HEADER_RE.sub("", updated)
        updated = _LEADING_SWARM_HEADER_RE.sub("", updated).lstrip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned.strip()[:200]


def _norm_title_source(raw: Any, default: str = "") -> str:
    val = str(raw or "").strip().lower()
    if val in _VALID_TITLE_SOURCES:
        return val
    return default if default in _VALID_TITLE_SOURCES else ""


def _is_raw_conv_id(title: str, conv_id: str = "") -> bool:
    t = (title or "").strip()
    if not t:
        return False
    if _RAW_CONV_ID_RE.match(t):
        return True
    cid = (conv_id or "").strip()
    if cid and cid.startswith("c_") and t == cid:
        return True
    return False


def _resolve_display_title(
    conv_id: str,
    cp_title: Any,
    cp_source: Any,
    cc_title: Any,
    cc_source: Any,
) -> tuple[str, str]:
    """Resolve effective display title & title_source without ever returning raw c_... IDs.

    Priority:
    1. cp.title ONLY when cp.title_source == 'manual'
    2. cc.title when cc.title_source == 'manual' (e.g. renamed unassigned chat)
    3. cc.title when cc.title_source in ('catalog', '') and non-empty
    4. cp.title when non-empty and not raw c_...
    5. cc.title ('fallback')
    6. '' (NEVER raw conv_id)
    """
    pt = _clean_conv_title(cp_title)
    ps = _norm_title_source(cp_source)
    ct = _clean_conv_title(cc_title)
    cs = _norm_title_source(cc_source)
    if _is_raw_conv_id(pt, conv_id):
        pt = ""
    if _is_raw_conv_id(ct, conv_id):
        ct = ""
    if ps == "manual" and pt:
        return pt, "manual"
    if cs == "manual" and ct:
        return ct, "manual"
    if ct and cs in ("catalog", ""):
        return ct, (cs or "catalog")
    if pt:
        return pt, ps
    if ct:
        return ct, cs
    return "", ""


def _invalidate_catalog_title_index() -> None:
    global _CATALOG_TITLE_INDEX_CACHE
    with _CATALOG_TITLE_INDEX_LOCK:
        _CATALOG_TITLE_INDEX_CACHE = None


def _chatinfo_store_path() -> Path | None:
    env_p = os.environ.get("FAST_HOST_CHATINFO_STORE_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    if sys.platform != "darwin":
        return None
    return (
        Path.home()
        / "Library"
        / "Caches"
        / "com.google.GeminiMacOS"
        / "Gemini"
        / "user1"
        / "ChatInfo2.store"
    )


def _empty_chatinfo_data() -> dict[str, Any]:
    return {
        "readable": False,
        "row_count": 0,
        "uuid_to_robin": {},
        "robin_to_uuid": {},
        "live_ids": frozenset(),
    }


def _load_chatinfo_cache() -> dict[str, Any]:
    """Read-only mtime-cached loader for Gemini.app CoreData ChatInfo2.store (with 3s negative cache on failure)."""
    global _CHATINFO_CACHE_SIG, _CHATINFO_CACHE_DATA, _CHATINFO_NEG_UNTIL, _CHATINFO_NEG_PATH
    store_path = _chatinfo_store_path()
    if store_path is None:
        return _empty_chatinfo_data()
    now_mono = time.monotonic()
    sp_str = str(store_path)
    with _CHATINFO_LOCK:
        if _CHATINFO_NEG_PATH == sp_str and now_mono < _CHATINFO_NEG_UNTIL:
            return _empty_chatinfo_data()
    try:
        st = store_path.stat()
    except OSError:
        with _CHATINFO_LOCK:
            _CHATINFO_NEG_PATH = sp_str
            _CHATINFO_NEG_UNTIL = now_mono + 3.0
        return _empty_chatinfo_data()
    wal_mtime = 0
    wal_size = 0
    try:
        wst = Path(f"{store_path}-wal").stat()
        wal_mtime = int(wst.st_mtime_ns)
        wal_size = int(wst.st_size)
    except OSError:
        pass
    sig = (str(store_path), int(st.st_mtime_ns), int(st.st_size), wal_mtime, wal_size)
    with _CHATINFO_LOCK:
        if _CHATINFO_CACHE_SIG == sig:
            return _CHATINFO_CACHE_DATA

    uuid_to_robin: dict[str, str] = {}
    robin_best: dict[str, tuple[float, str]] = {}
    live_ids: set[str] = set()
    row_count = 0
    readable = False
    uri = f"file:{quote(str(store_path), safe='/:')}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.25)
        conn.execute("PRAGMA query_only = ON")
        try:
            rows = conn.execute(
                "SELECT ZCHATUUID, ZROBINCONVERSATIONID, COALESCE(ZLASTUPDATEDTIME, 0) FROM ZCHATINFOSTOREDMODEL"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(
                "SELECT ZCHATUUID, ZROBINCONVERSATIONID, 0 FROM ZCHATINFOSTOREDMODEL"
            ).fetchall()
        readable = True
        row_count = len(rows)
        for raw_u, raw_r, raw_ts in rows:
            u = str(raw_u or "").strip()
            r = str(raw_r or "").strip()
            try:
                ts = float(raw_ts or 0.0)
            except (TypeError, ValueError):
                ts = 0.0
            if u:
                live_ids.add(u)
            if r:
                live_ids.add(r)
            if u and r:
                uuid_to_robin[u] = r
                prev = robin_best.get(r)
                if prev is None or ts >= prev[0]:
                    robin_best[r] = (ts, u)
    except Exception:
        with _CHATINFO_LOCK:
            _CHATINFO_NEG_PATH = sp_str
            _CHATINFO_NEG_UNTIL = time.monotonic() + 3.0
        return _empty_chatinfo_data()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    data = {
        "readable": readable,
        "row_count": row_count,
        "uuid_to_robin": uuid_to_robin,
        "robin_to_uuid": {r: u for r, (_, u) in robin_best.items()},
        "live_ids": frozenset(live_ids),
    }
    with _CHATINFO_LOCK:
        _CHATINFO_CACHE_SIG = sig
        _CHATINFO_CACHE_DATA = data
    return data


def canonicalize_conv_id(conv_id: str) -> str:
    """Map Gemini.app ZCHATUUID to its canonical ZROBINCONVERSATIONID when known; no-op otherwise."""
    cid = (conv_id or "").strip()
    if not cid or cid == PENDING_NEW_CHAT_CONV_ID or not cid.startswith("c_"):
        return cid
    data = _load_chatinfo_cache()
    if not data["readable"]:
        return cid
    return str(data["uuid_to_robin"].get(cid) or cid)


def get_chat_uuid_for_conv(conv_id: str) -> str:
    """Return Gemini.app ZCHATUUID for a conversation ID when known in ChatInfo2.store, else ''."""
    cid = (conv_id or "").strip()
    if not cid or cid == PENDING_NEW_CHAT_CONV_ID or not cid.startswith("c_"):
        return ""
    data = _load_chatinfo_cache()
    if not data["readable"]:
        return ""
    canon = str(data["uuid_to_robin"].get(cid) or cid)
    mapped = str(data["robin_to_uuid"].get(canon) or "")
    if mapped:
        return mapped
    if cid in data["live_ids"]:
        return cid
    return ""


def is_known_live_chat(conv_id: str) -> bool | None:
    """Return True/False if ChatInfo2.store is readable with >0 rows, else None."""
    cid = (conv_id or "").strip()
    if not cid:
        return None
    data = _load_chatinfo_cache()
    if not data["readable"] or data["row_count"] <= 0:
        return None
    live_ids = data["live_ids"]
    if cid in live_ids:
        return True
    canon = data["uuid_to_robin"].get(cid)
    if canon and canon in live_ids:
        return True
    return False


def _merge_title_pair(
    cur_title: str,
    cur_src: str,
    cur_epoch: float,
    old_title: str,
    old_src: str,
    old_epoch: float,
) -> tuple[str, str]:
    ct = _clean_conv_title(cur_title)
    cs = _norm_title_source(cur_src)
    ot = _clean_conv_title(old_title)
    osrc = _norm_title_source(old_src)
    if not ct and not ot:
        return "", ""
    if not ct:
        return ot, osrc
    if not ot:
        return ct, cs
    cr = _TITLE_SOURCE_RANK.get(cs, 0)
    orr = _TITLE_SOURCE_RANK.get(osrc, 0)
    if orr > cr:
        return ot, osrc
    if cr > orr:
        return ct, cs
    if old_epoch > cur_epoch:
        return ot, osrc
    return ct, cs


def reconcile_conv_aliases_and_ghosts(conn: sqlite3.Connection) -> dict[str, int]:
    """Idempotently merge ZCHATUUID aliases, clear Turn-1 shadowing titles, and soft-delete stale ghosts."""
    _ensure_conv_projects_table(conn)
    store = _load_chatinfo_cache()
    uuid_to_robin: dict[str, str] = store["uuid_to_robin"] if store["readable"] else {}

    merged_projects = 0
    merged_catalog = 0
    fixed_titles = 0
    soft_deleted = 0

    # 1. Merge ZCHATUUID duplicate rows in conv_projects -> canonical ZROBINCONVERSATIONID
    if uuid_to_robin:
        cp_rows = conn.execute(
            "SELECT conv_id, project_slug, updated_epoch, title, title_source, is_deleted FROM conv_projects"
        ).fetchall()
        cp_by_id = {str(r["conv_id"]): r for r in cp_rows}
        for r in cp_rows:
            old_id = str(r["conv_id"])
            if old_id == PENDING_NEW_CHAT_CONV_ID:
                continue
            canon = uuid_to_robin.get(old_id)
            if not canon or canon == old_id:
                continue
            cur = cp_by_id.get(canon)
            if cur is None:
                conn.execute("UPDATE conv_projects SET conv_id = ? WHERE conv_id = ?", (canon, old_id))
                cp_by_id[canon] = {
                    "conv_id": canon,
                    "project_slug": str(r["project_slug"]),
                    "updated_epoch": float(r["updated_epoch"] or 0.0),
                    "title": str(r["title"] or ""),
                    "title_source": str(r["title_source"] or ""),
                    "is_deleted": int(r["is_deleted"] or 0),
                }
            else:
                cur_del = int(cur["is_deleted"] or 0)
                old_del = int(r["is_deleted"] or 0)
                cur_ep = float(cur["updated_epoch"] or 0.0)
                old_ep = float(r["updated_epoch"] or 0.0)
                if cur_del == 1 and old_del == 0:
                    new_slug = str(r["project_slug"])
                elif old_del == 1 and cur_del == 0:
                    new_slug = str(cur["project_slug"])
                else:
                    new_slug = str(r["project_slug"]) if old_ep > cur_ep else str(cur["project_slug"])
                new_title, new_src = _merge_title_pair(
                    str(cur["title"] or ""),
                    str(cur["title_source"] or ""),
                    cur_ep,
                    str(r["title"] or ""),
                    str(r["title_source"] or ""),
                    old_ep,
                )
                new_ep = max(cur_ep, old_ep)
                new_del = min(cur_del, old_del)
                conn.execute(
                    """
                    UPDATE conv_projects
                    SET project_slug = ?, updated_epoch = ?, title = ?, title_source = ?, is_deleted = ?
                    WHERE conv_id = ?
                    """,
                    (new_slug, new_ep, new_title, new_src, new_del, canon),
                )
                conn.execute("DELETE FROM conv_projects WHERE conv_id = ?", (old_id,))
                cp_by_id[canon] = {
                    "conv_id": canon,
                    "project_slug": new_slug,
                    "updated_epoch": new_ep,
                    "title": new_title,
                    "title_source": new_src,
                    "is_deleted": new_del,
                }
            cp_by_id.pop(old_id, None)
            merged_projects += 1

        # 2. Merge ZCHATUUID duplicate rows in conv_catalog -> canonical ZROBINCONVERSATIONID
        cc_rows = conn.execute(
            "SELECT conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted FROM conv_catalog"
        ).fetchall()
        cc_by_id = {str(r["conv_id"]): r for r in cc_rows}
        for r in cc_rows:
            old_id = str(r["conv_id"])
            canon = uuid_to_robin.get(old_id)
            if not canon or canon == old_id:
                continue
            cur = cc_by_id.get(canon)
            if cur is None:
                conn.execute("UPDATE conv_catalog SET conv_id = ? WHERE conv_id = ?", (canon, old_id))
                cc_by_id[canon] = {
                    "conv_id": canon,
                    "title": str(r["title"] or ""),
                    "is_agent_chat": int(r["is_agent_chat"] or 0),
                    "updated_epoch": float(r["updated_epoch"] or 0.0),
                    "title_source": str(r["title_source"] or ""),
                    "is_deleted": int(r["is_deleted"] or 0),
                }
            else:
                cur_ep = float(cur["updated_epoch"] or 0.0)
                old_ep = float(r["updated_epoch"] or 0.0)
                new_title, new_src = _merge_title_pair(
                    str(cur["title"] or ""),
                    str(cur["title_source"] or ""),
                    cur_ep,
                    str(r["title"] or ""),
                    str(r["title_source"] or ""),
                    old_ep,
                )
                new_agent = max(int(cur["is_agent_chat"] or 0), int(r["is_agent_chat"] or 0))
                new_ep = max(cur_ep, old_ep)
                new_del = min(int(cur["is_deleted"] or 0), int(r["is_deleted"] or 0))
                conn.execute(
                    """
                    UPDATE conv_catalog
                    SET title = ?, is_agent_chat = ?, updated_epoch = ?, title_source = ?, is_deleted = ?
                    WHERE conv_id = ?
                    """,
                    (new_title, new_agent, new_ep, new_src, new_del, canon),
                )
                conn.execute("DELETE FROM conv_catalog WHERE conv_id = ?", (old_id,))
                cc_by_id[canon] = {
                    "conv_id": canon,
                    "title": new_title,
                    "is_agent_chat": new_agent,
                    "updated_epoch": new_ep,
                    "title_source": new_src,
                    "is_deleted": new_del,
                }
            cc_by_id.pop(old_id, None)
            merged_catalog += 1

    # 3. Clear legacy Turn-1 snippet shadowing in conv_projects (where title_source == '' and cc.title exists)
    shadow_rows = conn.execute(
        """
        SELECT cp.conv_id, cp.title AS cp_title, cc.title AS cc_title, cc.title_source AS cc_source
        FROM conv_projects cp
        LEFT JOIN conv_catalog cc ON cc.conv_id = cp.conv_id AND cc.is_deleted = 0
        WHERE cp.conv_id != ?
          AND cp.is_deleted = 0
          AND cp.title_source = ''
          AND TRIM(COALESCE(cp.title, '')) != ''
        """,
        (PENDING_NEW_CHAT_CONV_ID,),
    ).fetchall()
    for sr in shadow_rows:
        cid = str(sr["conv_id"])
        cp_t = _clean_conv_title(sr["cp_title"])
        cc_t = _clean_conv_title(sr["cc_title"])
        cc_s = _norm_title_source(sr["cc_source"])
        should_clear = _is_raw_conv_id(cp_t, cid) or (
            bool(cc_t)
            and not _is_raw_conv_id(cc_t, cid)
            and (cc_s == "catalog" or cp_t != cc_t)
        )
        if should_clear:
            conn.execute(
                "UPDATE conv_projects SET title = '' WHERE conv_id = ? AND title_source = ''",
                (cid,),
            )
            fixed_titles += 1

    # 4. Soft-delete stale ghost rows absent from BOTH ChatInfo2.store AND active conv_catalog
    if store["readable"] and store["row_count"] > 0:
        live_ids = store["live_ids"]
        cutoff = time.time() - _GHOST_MIN_AGE_SECONDS
        active_cat_ids = {
            str(r["conv_id"])
            for r in conn.execute("SELECT conv_id FROM conv_catalog WHERE is_deleted = 0").fetchall()
        }
        cand_rows = conn.execute(
            """
            SELECT conv_id, updated_epoch
            FROM conv_projects
            WHERE conv_id != ? AND is_deleted = 0
            """,
            (PENDING_NEW_CHAT_CONV_ID,),
        ).fetchall()
        for cr in cand_rows:
            cid = str(cr["conv_id"])
            ep = float(cr["updated_epoch"] or 0.0)
            if ep < cutoff and cid not in live_ids and cid not in active_cat_ids:
                conn.execute("UPDATE conv_projects SET is_deleted = 1 WHERE conv_id = ?", (cid,))
                soft_deleted += 1

    total = merged_projects + merged_catalog + fixed_titles + soft_deleted
    if total > 0:
        conn.commit()
        _invalidate_catalog_title_index()

    return {
        "merged_projects": merged_projects,
        "merged_catalog": merged_catalog,
        "fixed_titles": fixed_titles,
        "soft_deleted": soft_deleted,
    }


def _ensure_conv_projects_table(conn: sqlite3.Connection) -> None:
    """Idempotently ensure conv_projects and conv_catalog tables & v2 columns exist in memory_index.db."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conv_projects (
            conv_id TEXT PRIMARY KEY,
            project_slug TEXT NOT NULL,
            updated_epoch REAL NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            title_source TEXT NOT NULL DEFAULT '',
            is_deleted INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_projects)").fetchall()}
    if "title" not in cols:
        conn.execute("ALTER TABLE conv_projects ADD COLUMN title TEXT NOT NULL DEFAULT ''")
    if "title_source" not in cols:
        conn.execute("ALTER TABLE conv_projects ADD COLUMN title_source TEXT NOT NULL DEFAULT ''")
    if "is_deleted" not in cols:
        conn.execute("ALTER TABLE conv_projects ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conv_catalog (
            conv_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            is_agent_chat INTEGER NOT NULL DEFAULT 0,
            updated_epoch REAL NOT NULL DEFAULT 0,
            title_source TEXT NOT NULL DEFAULT '',
            is_deleted INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    cat_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_catalog)").fetchall()}
    if "title_source" not in cat_cols:
        conn.execute("ALTER TABLE conv_catalog ADD COLUMN title_source TEXT NOT NULL DEFAULT ''")
    if "is_deleted" not in cat_cols:
        conn.execute("ALTER TABLE conv_catalog ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0")


def _get_git_dirty_pool() -> ThreadPoolExecutor:
    global _GIT_DIRTY_POOL
    if _GIT_DIRTY_POOL is None:
        with _GIT_CACHE_LOCK:
            if _GIT_DIRTY_POOL is None:
                _GIT_DIRTY_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="git-dirty")
    return _GIT_DIRTY_POOL


def _read_git_branch_cached(root_path: str, fallback: str = "") -> str:
    """Read current git branch directly from .git/HEAD with 5s TTL (zero subprocesses)."""
    if not root_path:
        return fallback
    now = time.monotonic()
    with _GIT_CACHE_LOCK:
        cached = _GIT_BRANCH_CACHE.get(root_path)
        if cached is not None and (now - cached[0]) < _GIT_BRANCH_TTL:
            return cached[1] or fallback

    branch = ""
    try:
        git_dir, _ = resolve_git_worktree_dirs(Path(root_path))
        if git_dir is not None:
            head_file = git_dir / "HEAD"
            if head_file.is_file():
                head_txt = head_file.read_text(encoding="utf-8", errors="replace").strip()
                if head_txt.startswith("ref: refs/heads/"):
                    branch = head_txt[len("ref: refs/heads/") :].strip()
                elif len(head_txt) >= 7 and all(ch in "0123456789abcdefABCDEF" for ch in head_txt[:7]):
                    branch = f"detached@{head_txt[:7]}"
    except OSError:
        pass

    result = branch or fallback
    with _GIT_CACHE_LOCK:
        if len(_GIT_BRANCH_CACHE) > 512:
            _GIT_BRANCH_CACHE.clear()
        _GIT_BRANCH_CACHE[root_path] = (now, result)
    return result


def _probe_git_dirty_worker(root_path: str) -> None:
    count: int | None = None
    try:
        git_bin = shutil.which("git")
        if git_bin and os.path.isdir(root_path):
            gp = subprocess.run(
                [git_bin, "-C", root_path, "status", "--porcelain", "-uno"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=2.0,
                stdin=subprocess.DEVNULL,
            )
            if gp.returncode == 0:
                count = sum(1 for ln in (gp.stdout or "").splitlines() if ln.strip())
    except Exception:
        count = None
    now = time.monotonic()
    with _GIT_CACHE_LOCK:
        if len(_GIT_DIRTY_CACHE) > 256:
            _GIT_DIRTY_CACHE.clear()
        _GIT_DIRTY_CACHE[root_path] = (now, count)
        _GIT_DIRTY_INFLIGHT.discard(root_path)


def _get_git_dirty_cached(root_path: str) -> int | None:
    if not root_path:
        return None
    with _GIT_CACHE_LOCK:
        cached = _GIT_DIRTY_CACHE.get(root_path)
        return cached[1] if cached is not None else None


def _schedule_git_dirty_refresh(root_paths: list[str]) -> None:
    """Non-blocking background refresh of git_dirty_count (25s TTL) for top candidate repos."""
    if not root_paths:
        return
    now = time.monotonic()
    to_submit: list[str] = []
    with _GIT_CACHE_LOCK:
        for rp in root_paths:
            if not rp or rp in _GIT_DIRTY_INFLIGHT:
                continue
            cached = _GIT_DIRTY_CACHE.get(rp)
            if cached is not None and (now - cached[0]) < _GIT_DIRTY_TTL:
                continue
            _GIT_DIRTY_INFLIGHT.add(rp)
            to_submit.append(rp)
    if not to_submit:
        return
    pool = _get_git_dirty_pool()
    for rp in to_submit:
        try:
            pool.submit(_probe_git_dirty_worker, rp)
        except Exception:
            with _GIT_CACHE_LOCK:
                _GIT_DIRTY_INFLIGHT.discard(rp)


def _brief_from_project_record(rec: dict[str, Any]) -> dict[str, Any]:
    """Build compact bridge/overlay project brief from an already-hydrated project dict without DB queries."""
    rp = Path(str(rec["root_path"]))
    git_branch = str(rec.get("git_branch") or "")
    instructions_file = ""
    for fname in _INSTRUCTIONS_PRIORITY:
        fp = rp / fname
        try:
            if fp.is_file() and fp.stat().st_size > 0:
                instructions_file = fname
                break
        except OSError:
            continue

    summary = ""
    fh_json = rp / ".fast-host.json"
    try:
        if fh_json.is_file() and fh_json.stat().st_size > 0:
            cfg = json.loads(fh_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cfg, dict):
                raw_sum = cfg.get("summary")
                if isinstance(raw_sum, str) and raw_sum.strip():
                    summary = " ".join(raw_sum.split())[:120]
    except Exception:
        pass

    return {
        "slug": str(rec["slug"]),
        "root_path": str(rec["root_path"]),
        "stack": str(rec.get("stack") or ""),
        "git_branch": git_branch,
        "instructions_file": instructions_file,
        "open_todos": int(rec.get("open_todos", 0)),
        "summary": summary,
    }


def get_sidebar_selected_project() -> str | None:
    """Return the sidebar-selected project slug from workspace_state (or None if unset)."""
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT value FROM workspace_state WHERE key = 'sidebar_selected_project' LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
        if row and str(row["value"]).strip():
            return str(row["value"]).strip()
    except Exception:
        pass
    return None


def set_sidebar_selected_project(slug: str | None, *, sync_active: bool = True) -> dict[str, Any]:
    """Persist or clear the locked sidebar project, bind __pending_new_chat__, and optionally sync active_project."""
    raw_slug = (slug or "").strip()
    if not raw_slug:
        cleared = False
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                cur = conn.execute("DELETE FROM workspace_state WHERE key = 'sidebar_selected_project'")
                conn.execute("DELETE FROM conv_projects WHERE conv_id = ?", (PENDING_NEW_CHAT_CONV_ID,))
                cleared = cur.rowcount > 0
                conn.commit()
            finally:
                conn.close()
        return {
            "ok": True,
            "selected_project": None,
            "slug": None,
            "cleared": cleared,
            "project": None,
        }

    res = resolve_registered_project(raw_slug, allow_lazy_scan=False, fuzzy_threshold=0.80)
    matched = res.get("project")
    if not res.get("ok") or matched is None:
        return {
            "ok": False,
            "code": "project_not_found",
            "error": (
                f"Ambiguous or unknown project '{slug}'."
                if res.get("ambiguous")
                else f"Project '{slug}' not found in registry."
            ),
            "ambiguous": bool(res.get("ambiguous", False)),
            "candidates": res.get("candidates", []),
            "suggestions": res.get("suggestions", []),
        }

    rp = Path(str(matched["root_path"]))
    if not rp.is_dir():
        return {
            "ok": False,
            "code": "project_path_missing",
            "error": f"Registered project directory no longer exists: {rp}",
            "slug": matched["slug"],
        }

    target_slug = str(matched["slug"])
    now = time.time()
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            conn.execute(
                """
                INSERT INTO workspace_state(key, value, updated_epoch)
                VALUES ('sidebar_selected_project', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                """,
                (target_slug, now),
            )
            conn.execute(
                """
                INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, title, title_source, is_deleted)
                VALUES (?, ?, ?, '', '', 0)
                ON CONFLICT(conv_id) DO UPDATE SET
                    project_slug = excluded.project_slug,
                    updated_epoch = excluded.updated_epoch,
                    is_deleted = 0
                """,
                (PENDING_NEW_CHAT_CONV_ID, target_slug, now),
            )
            conn.execute(
                "UPDATE projects_registry SET last_used_epoch = ? WHERE slug = ?",
                (now, target_slug),
            )
            conn.commit()
        finally:
            conn.close()

    if sync_active:
        set_active_project(target_slug, source="overlay")

    brief = build_project_bridge_brief(target_slug)
    return {
        "ok": True,
        "selected_project": target_slug,
        "slug": target_slug,
        "match_type": res.get("match_type", "exact"),
        "root_path": str(rp.resolve()),
        "sync_active": bool(sync_active),
        "active_project": target_slug if sync_active else get_active_project_slug(),
        "project": brief,
    }


def prepare_new_chat_project(slug: str) -> dict[str, Any]:
    """Atomically set __pending_new_chat__, sidebar_selected_project, and active_project in one transaction."""
    raw_slug = (slug or "").strip()
    if not raw_slug:
        return {"ok": False, "code": "invalid_slug", "error": "slug is required."}

    res = resolve_registered_project(raw_slug, allow_lazy_scan=False, fuzzy_threshold=0.80)
    matched = res.get("project")
    if not res.get("ok") or matched is None:
        return {
            "ok": False,
            "code": "project_not_found",
            "error": (
                f"Ambiguous or unknown project '{slug}'."
                if res.get("ambiguous")
                else f"Project '{slug}' not found in registry."
            ),
            "ambiguous": bool(res.get("ambiguous", False)),
            "candidates": res.get("candidates", []),
            "suggestions": res.get("suggestions", []),
        }

    rp = Path(str(matched["root_path"]))
    if not rp.is_dir():
        return {
            "ok": False,
            "code": "project_path_missing",
            "error": f"Registered project directory no longer exists: {rp}",
            "slug": matched["slug"],
        }

    target_slug = str(matched["slug"])
    resolved_root = str(rp.resolve())
    now = time.time()
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            conn.execute(
                """
                INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, title, title_source, is_deleted)
                VALUES (?, ?, ?, '', '', 0)
                ON CONFLICT(conv_id) DO UPDATE SET
                    project_slug = excluded.project_slug,
                    updated_epoch = excluded.updated_epoch,
                    is_deleted = 0
                """,
                (PENDING_NEW_CHAT_CONV_ID, target_slug, now),
            )
            conn.execute(
                """
                INSERT INTO workspace_state(key, value, updated_epoch)
                VALUES ('sidebar_selected_project', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                """,
                (target_slug, now),
            )
            prev_row = conn.execute(
                "SELECT value FROM workspace_state WHERE key = 'active_project' LIMIT 1"
            ).fetchone()
            prev_active = str(prev_row["value"] or "").strip() if prev_row else ""
            active_changed = prev_active != target_slug
            conn.execute(
                """
                INSERT INTO workspace_state(key, value, updated_epoch)
                VALUES ('active_project', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                """,
                (target_slug, now),
            )
            conn.execute(
                "UPDATE projects_registry SET last_used_epoch = ? WHERE slug = ?",
                (now, target_slug),
            )
            conn.commit()
        finally:
            conn.close()

    if active_changed:
        _notify_active_project_change(target_slug, resolved_root, source="overlay")
    brief = build_project_bridge_brief(target_slug)
    return {
        "ok": True,
        "slug": target_slug,
        "selected_project": target_slug,
        "active_project": target_slug,
        "pending_conv_id": PENDING_NEW_CHAT_CONV_ID,
        "match_type": res.get("match_type", "exact"),
        "root_path": resolved_root,
        "project": brief,
    }


def clear_pending_new_chat() -> dict[str, Any]:
    """Clear any armed __pending_new_chat__ binding so the next new chat stays standalone (no project)."""
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            cur = conn.execute(
                "DELETE FROM conv_projects WHERE conv_id = ?",
                (PENDING_NEW_CHAT_CONV_ID,),
            )
            cleared = cur.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    return {
        "ok": True,
        "standalone": True,
        "cleared_pending": cleared,
        "pending_conv_id": PENDING_NEW_CHAT_CONV_ID,
    }


_EPHEMERAL_ERROR_TITLES = frozenset({"图像生成失败", "生成失败", "超出任务数量上限"})


def hide_ephemeral_conversations(conv_ids: list[str], *, source: str = "ephemeral") -> int:
    """Permanently mark throwaway gen_image or automated subagent conversations as hidden in conv_catalog."""
    if not conv_ids:
        return 0
    eff_src = source if source in ("ephemeral", "subagent") else "ephemeral"
    now = time.time()
    rows_to_hide: list[tuple[str, float, str]] = []
    for raw in conv_ids:
        cid = canonicalize_conv_id(str(raw or "").strip())
        if cid and cid.startswith("c_") and cid != PENDING_NEW_CHAT_CONV_ID:
            rows_to_hide.append((cid, now, eff_src))
    if not rows_to_hide:
        return 0
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            conn.executemany(
                """
                INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                VALUES (?, '', 0, ?, ?, 1)
                ON CONFLICT(conv_id) DO UPDATE SET
                    title_source = excluded.title_source,
                    is_deleted = 1,
                    updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch)
                """,
                rows_to_hide,
            )
            conn.commit()
        finally:
            conn.close()
    _invalidate_catalog_title_index()
    return len(rows_to_hide)


def upsert_conv_catalog(items: list[dict[str, Any]], *, title_source: str = "catalog", backfill_only: bool = False) -> int:
    """Upsert conversation metadata into conv_catalog with alias canonicalization and title_source priority."""
    if not isinstance(items, list) or not items:
        return 0
    default_src = _norm_title_source(title_source, default="catalog") or "catalog"
    now = time.time()
    cleaned: list[tuple[str, str, int, float, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_cid = str(item.get("conv_id") or "").strip()
        if not raw_cid or not raw_cid.startswith("c_") or len(raw_cid) > 128:
            continue
        if any(ch in raw_cid for ch in ("\r", "\n", "\x00")):
            continue
        cid = canonicalize_conv_id(raw_cid)
        if not cid or not cid.startswith("c_") or len(cid) > 128:
            continue
        title = _clean_conv_title(item.get("title"))
        if _is_raw_conv_id(title, cid) or _is_raw_conv_id(title, raw_cid):
            title = ""
        item_src = _norm_title_source(item.get("title_source"), default=default_src) if "title_source" in item else default_src
        if not title:
            item_src = ""
        is_agent = 1 if item.get("is_agent_chat") else 0
        ts = now
        raw_ts = item.get("updated_epoch")
        if raw_ts is not None and raw_ts != "":
            try:
                parsed_ts = float(raw_ts)
                if parsed_ts > 0:
                    ts = parsed_ts
            except (TypeError, ValueError):
                pass
        cleaned.append((cid, title, is_agent, ts, item_src))

    if not cleaned:
        return 0

    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            if backfill_only:
                conn.executemany(
                    """
                    INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                    VALUES (?, ?, ?, ?, ?, 0)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        title = CASE
                            WHEN excluded.title = '' THEN conv_catalog.title
                            WHEN conv_catalog.title = '' OR conv_catalog.title_source IN ('', 'fallback') THEN excluded.title
                            ELSE conv_catalog.title
                        END,
                        title_source = CASE
                            WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN conv_catalog.title_source
                            WHEN excluded.title = '' THEN conv_catalog.title_source
                            WHEN conv_catalog.title = '' OR conv_catalog.title_source IN ('', 'fallback') THEN excluded.title_source
                            ELSE conv_catalog.title_source
                        END,
                        is_agent_chat = MAX(conv_catalog.is_agent_chat, excluded.is_agent_chat),
                        is_deleted = CASE
                            WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN 1
                            ELSE 0
                        END
                    """,
                    cleaned,
                )
            else:
                conn.executemany(
                    """
                    INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                    VALUES (?, ?, ?, ?, ?, 0)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        title = CASE
                            WHEN excluded.title = '' THEN conv_catalog.title
                            WHEN excluded.title_source = 'manual' THEN excluded.title
                            WHEN conv_catalog.title_source = 'manual' AND conv_catalog.title != '' THEN conv_catalog.title
                            WHEN conv_catalog.title = '' THEN excluded.title
                            WHEN excluded.title_source = 'catalog' AND conv_catalog.title_source IN ('fallback', '') THEN excluded.title
                            WHEN excluded.title_source = 'fallback' AND conv_catalog.title_source = 'catalog' THEN conv_catalog.title
                            WHEN excluded.updated_epoch >= conv_catalog.updated_epoch THEN excluded.title
                            ELSE conv_catalog.title
                        END,
                        title_source = CASE
                            WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN conv_catalog.title_source
                            WHEN excluded.title = '' THEN conv_catalog.title_source
                            WHEN excluded.title_source = 'manual' THEN 'manual'
                            WHEN conv_catalog.title_source = 'manual' AND conv_catalog.title != '' THEN 'manual'
                            WHEN conv_catalog.title = '' THEN excluded.title_source
                            WHEN excluded.title_source = 'catalog' AND conv_catalog.title_source IN ('fallback', '') THEN 'catalog'
                            WHEN excluded.title_source = 'fallback' AND conv_catalog.title_source = 'catalog' THEN 'catalog'
                            WHEN excluded.updated_epoch >= conv_catalog.updated_epoch THEN excluded.title_source
                            ELSE conv_catalog.title_source
                        END,
                        is_agent_chat = MAX(conv_catalog.is_agent_chat, excluded.is_agent_chat),
                        updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch),
                        is_deleted = CASE
                            WHEN conv_catalog.title_source IN ('ephemeral', 'subagent') THEN 1
                            ELSE 0
                        END
                    """,
                    cleaned,
                )
            conn.commit()
        finally:
            conn.close()
    _invalidate_catalog_title_index()
    return len(cleaned)


def build_project_bridge_brief(slug: str) -> dict[str, Any] | None:
    """Return a fast (<20ms) compact project brief for bridge/overlay consumers."""
    rec = get_project(slug)
    if rec is None or not rec.get("exists"):
        return None
    rp = Path(str(rec["root_path"]))

    # Refresh branch directly from .git/HEAD without spawning a git subprocess.
    git_branch = str(rec.get("git_branch") or "")
    git_dir, _ = resolve_git_worktree_dirs(rp)
    if git_dir is not None:
        head_file = git_dir / "HEAD"
        try:
            if head_file.is_file():
                head_txt = head_file.read_text(encoding="utf-8", errors="replace").strip()
                if head_txt.startswith("ref: refs/heads/"):
                    git_branch = head_txt[len("ref: refs/heads/") :].strip()
        except OSError:
            pass

    instructions_file = ""
    for fname in _INSTRUCTIONS_PRIORITY:
        fp = rp / fname
        try:
            if fp.is_file() and fp.stat().st_size > 0:
                instructions_file = fname
                break
        except OSError:
            continue

    summary = ""
    fh_json = rp / ".fast-host.json"
    try:
        if fh_json.is_file() and fh_json.stat().st_size > 0:
            cfg = json.loads(fh_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cfg, dict):
                raw_sum = cfg.get("summary")
                if isinstance(raw_sum, str) and raw_sum.strip():
                    summary = " ".join(raw_sum.split())[:120]
    except Exception:
        pass

    return {
        "slug": str(rec["slug"]),
        "root_path": str(rec["root_path"]),
        "stack": str(rec.get("stack") or ""),
        "git_branch": git_branch,
        "instructions_file": instructions_file,
        "open_todos": int(rec.get("open_todos", 0)),
        "summary": summary,
    }


def bind_conversation_project(
    conv_id: str,
    slug: str,
    *,
    title: str = "",
    sync_active: bool = False,
    sync_sidebar: bool = False,
    title_source: str = "",
) -> dict[str, Any]:
    """Bind a conversation ID (including '__pending_new_chat__') to a registered project."""
    raw_cid = (conv_id or "").strip()
    if not raw_cid:
        return {"ok": False, "code": "invalid_conv_id", "error": "conv_id is required."}
    cid = canonicalize_conv_id(raw_cid)
    raw_slug = (slug or "").strip()
    if not raw_slug:
        return {"ok": False, "code": "invalid_slug", "error": "slug is required to bind a project."}

    res = resolve_registered_project(raw_slug, allow_lazy_scan=False, fuzzy_threshold=0.80)
    matched = res.get("project")
    if not res.get("ok") or matched is None:
        return {
            "ok": False,
            "code": "project_not_found",
            "error": (
                f"Ambiguous or unknown project '{slug}'."
                if res.get("ambiguous")
                else f"Project '{slug}' not found in registry."
            ),
            "ambiguous": bool(res.get("ambiguous", False)),
            "candidates": res.get("candidates", []),
            "suggestions": res.get("suggestions", []),
        }

    rp = Path(str(matched["root_path"]))
    if not rp.is_dir():
        return {
            "ok": False,
            "code": "project_path_missing",
            "error": f"Registered project directory no longer exists: {rp}",
            "slug": matched["slug"],
        }

    target_slug = str(matched["slug"])
    clean_title = _clean_conv_title(title)
    if _is_raw_conv_id(clean_title, cid) or _is_raw_conv_id(clean_title, raw_cid):
        clean_title = ""
    norm_src = _norm_title_source(title_source) if clean_title else ""
    now = time.time()
    persisted_title = clean_title
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            if raw_cid != cid and raw_cid != PENDING_NEW_CHAT_CONV_ID:
                conn.execute("DELETE FROM conv_projects WHERE conv_id = ?", (raw_cid,))
            conn.execute(
                """
                INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, title, title_source, is_deleted)
                VALUES (?, ?, ?, ?, ?, 0)
                ON CONFLICT(conv_id) DO UPDATE SET
                    project_slug = excluded.project_slug,
                    updated_epoch = excluded.updated_epoch,
                    title = CASE
                        WHEN excluded.title = '' THEN conv_projects.title
                        WHEN conv_projects.title_source = 'manual' AND excluded.title_source != 'manual' THEN conv_projects.title
                        ELSE excluded.title
                    END,
                    title_source = CASE
                        WHEN excluded.title = '' THEN conv_projects.title_source
                        WHEN conv_projects.title_source = 'manual' AND excluded.title_source != 'manual' THEN 'manual'
                        ELSE excluded.title_source
                    END,
                    is_deleted = 0
                """,
                (cid, target_slug, now, clean_title, norm_src),
            )
            if cid.startswith("c_") and len(cid) <= 128 and clean_title and not any(ch in cid for ch in ("\r", "\n", "\x00")):
                cat_src = norm_src or "fallback"
                conn.execute(
                    """
                    INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                    VALUES (?, ?, 0, ?, ?, 0)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        title = CASE
                            WHEN excluded.title = '' THEN conv_catalog.title
                            WHEN excluded.title_source = 'manual' THEN excluded.title
                            WHEN conv_catalog.title_source = 'manual' AND conv_catalog.title != '' THEN conv_catalog.title
                            WHEN conv_catalog.title = '' THEN excluded.title
                            WHEN excluded.title_source = 'catalog' AND conv_catalog.title_source IN ('fallback', '') THEN excluded.title
                            WHEN excluded.title_source = 'fallback' AND conv_catalog.title_source = 'catalog' THEN conv_catalog.title
                            WHEN excluded.updated_epoch >= conv_catalog.updated_epoch THEN excluded.title
                            ELSE conv_catalog.title
                        END,
                        title_source = CASE
                            WHEN excluded.title = '' THEN conv_catalog.title_source
                            WHEN excluded.title_source = 'manual' THEN 'manual'
                            WHEN conv_catalog.title_source = 'manual' AND conv_catalog.title != '' THEN 'manual'
                            WHEN conv_catalog.title = '' THEN excluded.title_source
                            WHEN excluded.title_source = 'catalog' AND conv_catalog.title_source IN ('fallback', '') THEN 'catalog'
                            WHEN excluded.title_source = 'fallback' AND conv_catalog.title_source = 'catalog' THEN 'catalog'
                            WHEN excluded.updated_epoch >= conv_catalog.updated_epoch THEN excluded.title_source
                            ELSE conv_catalog.title_source
                        END,
                        updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch),
                        is_deleted = 0
                    """,
                    (cid, clean_title, now, cat_src),
                )
            if sync_sidebar:
                conn.execute(
                    """
                    INSERT INTO workspace_state(key, value, updated_epoch)
                    VALUES ('sidebar_selected_project', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_epoch = excluded.updated_epoch
                    """,
                    (target_slug, now),
                )
            row_t = conn.execute("SELECT title FROM conv_projects WHERE conv_id = ? LIMIT 1", (cid,)).fetchone()
            if row_t is not None:
                persisted_title = str(row_t["title"] or "")
            conn.execute(
                "UPDATE projects_registry SET last_used_epoch = ? WHERE slug = ?",
                (now, target_slug),
            )
            conn.commit()
        finally:
            conn.close()
    _invalidate_catalog_title_index()

    if sync_active:
        set_active_project(target_slug, source="overlay")

    brief = build_project_bridge_brief(target_slug)
    return {
        "ok": True,
        "conv_id": cid,
        "project_slug": target_slug,
        "slug": target_slug,
        "title": persisted_title,
        "match_type": res.get("match_type", "exact"),
        "root_path": str(rp.resolve()),
        "sync_active": bool(sync_active),
        "sync_sidebar": bool(sync_sidebar),
        "project": brief,
    }


def rename_conversation_title(conv_id: str, title: str) -> dict[str, Any]:
    """Manually rename a conversation (bound or unassigned), setting title_source='manual' and preserving updated_epoch."""
    raw_cid = (conv_id or "").strip()
    if not raw_cid:
        return {"ok": False, "code": "invalid_conv_id", "error": "conv_id is required."}
    cid = canonicalize_conv_id(raw_cid)
    clean_title = _clean_conv_title(title)
    if not clean_title:
        return {"ok": False, "code": "invalid_title", "error": "title is required."}
    now = time.time()
    updated_binding = False
    updated_catalog = False
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            existing_cp = conn.execute(
                "SELECT updated_epoch FROM conv_projects WHERE conv_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
            cur_p = conn.execute(
                """
                UPDATE conv_projects
                SET title = ?, title_source = 'manual', is_deleted = 0
                WHERE conv_id = ?
                """,
                (clean_title, cid),
            )
            updated_binding = cur_p.rowcount > 0
            insert_epoch = (
                float(existing_cp["updated_epoch"])
                if existing_cp is not None and float(existing_cp["updated_epoch"] or 0.0) > 0.0
                else now
            )
            if cid.startswith("c_") and len(cid) <= 128 and not any(ch in cid for ch in ("\r", "\n", "\x00")):
                conn.execute(
                    """
                    INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted)
                    VALUES (?, ?, 0, ?, 'manual', 0)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        title = excluded.title,
                        title_source = 'manual',
                        is_deleted = 0
                    """,
                    (cid, clean_title, insert_epoch),
                )
                updated_catalog = True
            else:
                cur_c = conn.execute(
                    """
                    UPDATE conv_catalog
                    SET title = ?, title_source = 'manual', is_deleted = 0
                    WHERE conv_id = ?
                    """,
                    (clean_title, cid),
                )
                updated_catalog = cur_c.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    _invalidate_catalog_title_index()
    return {
        "ok": True,
        "conv_id": cid,
        "title": clean_title,
        "title_source": "manual",
        "updated_binding": updated_binding,
        "updated_catalog": updated_catalog,
    }


def unbind_conversation_project(conv_id: str) -> dict[str, Any]:
    """Remove any per-conversation project binding for conv_id (canonicalized)."""
    raw_cid = (conv_id or "").strip()
    if not raw_cid:
        return {"ok": False, "code": "invalid_conv_id", "error": "conv_id is required."}
    cid = canonicalize_conv_id(raw_cid)
    removed = False
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            if cid != raw_cid:
                cur = conn.execute(
                    "DELETE FROM conv_projects WHERE conv_id = ? OR conv_id = ?",
                    (cid, raw_cid),
                )
            else:
                cur = conn.execute("DELETE FROM conv_projects WHERE conv_id = ?", (cid,))
            removed = cur.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    _invalidate_catalog_title_index()
    return {"ok": True, "conv_id": cid, "unbound": removed, "cleared": removed}


def get_conversation_project(conv_id: str) -> dict[str, Any] | None:
    """Return the full registered project record bound to conv_id (canonicalized) if it exists on disk, else None."""
    raw_cid = (conv_id or "").strip()
    if not raw_cid:
        return None
    cid = canonicalize_conv_id(raw_cid)
    alt_uuid = get_chat_uuid_for_conv(cid) if cid != PENDING_NEW_CHAT_CONV_ID else ""
    candidates = [cid]
    if raw_cid != cid:
        candidates.append(raw_cid)
    if alt_uuid and alt_uuid not in candidates:
        candidates.append(alt_uuid)
    slug = ""
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                for cand in candidates:
                    row = conn.execute(
                        "SELECT project_slug FROM conv_projects WHERE conv_id = ? AND is_deleted = 0 LIMIT 1",
                        (cand,),
                    ).fetchone()
                    if row and str(row["project_slug"]).strip():
                        slug = str(row["project_slug"]).strip()
                        break
            finally:
                conn.close()
    except Exception:
        return None
    if not slug:
        return None
    rec = get_project(slug)
    if rec is None or not rec.get("exists"):
        return None
    return rec


def list_conversation_projects() -> dict[str, str]:
    """Return a {conv_id: project_slug} mapping for all active bound conversations."""
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                rows = conn.execute(
                    """
                    SELECT conv_id, project_slug
                    FROM conv_projects
                    WHERE is_deleted = 0
                    ORDER BY updated_epoch DESC, conv_id ASC
                    """
                ).fetchall()
            finally:
                conn.close()
        return {
            str(r["conv_id"]): str(r["project_slug"])
            for r in rows
            if str(r["conv_id"]).strip() and str(r["project_slug"]).strip()
        }
    except Exception:
        return {}


def list_project_conversations(slug: str, limit: int = 100) -> list[dict[str, Any]]:
    """Return all non-deleted conversations bound to slug, joined with conv_catalog for effective title and ordering."""
    raw = (slug or "").strip().strip("/")
    if not raw:
        return []
    rec = get_project(raw)
    target_slug = str(rec["slug"]) if rec is not None else _norm_project(raw)
    if not target_slug:
        return []
    lim = max(1, int(limit))
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                rows = conn.execute(
                    """
                    SELECT
                        cp.conv_id AS conv_id,
                        cp.project_slug AS project_slug,
                        COALESCE(cp.title, '') AS cp_title,
                        COALESCE(cp.title_source, '') AS cp_source,
                        COALESCE(cc.title, '') AS cc_title,
                        COALESCE(cc.title_source, '') AS cc_source,
                        COALESCE(cc.is_agent_chat, 0) AS is_agent_chat,
                        MAX(COALESCE(cp.updated_epoch, 0), COALESCE(cc.updated_epoch, 0)) AS updated_epoch
                    FROM conv_projects cp
                    LEFT JOIN conv_catalog cc ON cc.conv_id = cp.conv_id AND cc.is_deleted = 0
                    WHERE cp.project_slug = ?
                      AND cp.conv_id != ?
                      AND cp.is_deleted = 0
                    ORDER BY MAX(COALESCE(cp.updated_epoch, 0), COALESCE(cc.updated_epoch, 0)) DESC, cp.conv_id ASC
                    LIMIT ?
                    """,
                    (target_slug, PENDING_NEW_CHAT_CONV_ID, lim),
                ).fetchall()
            finally:
                conn.close()
        out: list[dict[str, Any]] = []
        for r in rows:
            cid = str(r["conv_id"])
            title, title_src = _resolve_display_title(
                cid, r["cp_title"], r["cp_source"], r["cc_title"], r["cc_source"]
            )
            out.append(
                {
                    "conv_id": cid,
                    "chat_uuid": get_chat_uuid_for_conv(cid),
                    "project_slug": str(r["project_slug"]),
                    "title": title,
                    "title_source": title_src,
                    "is_agent_chat": bool(r["is_agent_chat"]),
                    "updated_epoch": float(r["updated_epoch"] or 0.0),
                }
            )
        return out
    except Exception:
        return []


def list_catalog_conversations(limit: int = 120) -> list[dict[str, Any]]:
    """Return non-deleted conversations from conv_catalog (LEFT JOINed with conv_projects), newest first."""
    lim = max(1, int(limit))
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                rows = conn.execute(
                    """
                    SELECT
                        cc.conv_id AS conv_id,
                        COALESCE(cc.title, '') AS cc_title,
                        COALESCE(cc.title_source, '') AS cc_source,
                        COALESCE(cp.title, '') AS cp_title,
                        COALESCE(cp.title_source, '') AS cp_source,
                        COALESCE(cc.is_agent_chat, 0) AS is_agent_chat,
                        cp.project_slug AS bound_project,
                        COALESCE(cc.updated_epoch, 0) AS updated_epoch
                    FROM conv_catalog cc
                    LEFT JOIN conv_projects cp ON cp.conv_id = cc.conv_id AND cp.is_deleted = 0
                    WHERE cc.is_deleted = 0
                    ORDER BY COALESCE(cc.updated_epoch, 0) DESC, cc.conv_id ASC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            finally:
                conn.close()
        out: list[dict[str, Any]] = []
        for r in rows:
            cid = str(r["conv_id"])
            title, title_src = _resolve_display_title(
                cid, r["cp_title"], r["cp_source"], r["cc_title"], r["cc_source"]
            )
            out.append(
                {
                    "conv_id": cid,
                    "chat_uuid": get_chat_uuid_for_conv(cid),
                    "title": title,
                    "title_source": title_src,
                    "is_agent_chat": bool(r["is_agent_chat"]),
                    "bound_project": (str(r["bound_project"]).strip() or None) if r["bound_project"] is not None else None,
                    "updated_epoch": float(r["updated_epoch"] or 0.0),
                }
            )
        return out
    except Exception:
        return []


def get_catalog_title_index() -> list[dict[str, Any]]:
    """Return a cached (<0.2ms warm) title index across all active conversations for AX window-title matching."""
    global _CATALOG_TITLE_INDEX_CACHE
    db_key = str(get_memory_db_path())
    now = time.monotonic()
    with _CATALOG_TITLE_INDEX_LOCK:
        if (
            _CATALOG_TITLE_INDEX_CACHE is not None
            and _CATALOG_TITLE_INDEX_CACHE[0] == db_key
            and (now - _CATALOG_TITLE_INDEX_CACHE[1]) < _CATALOG_TITLE_INDEX_TTL
        ):
            return _CATALOG_TITLE_INDEX_CACHE[2]

    entries: list[dict[str, Any]] = []
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                cc_rows = conn.execute(
                    """
                    SELECT conv_id, title, title_source, updated_epoch
                    FROM conv_catalog
                    WHERE is_deleted = 0
                    """
                ).fetchall()
                cp_rows = conn.execute(
                    """
                    SELECT conv_id, title, title_source, updated_epoch
                    FROM conv_projects
                    WHERE is_deleted = 0 AND conv_id != ?
                    """,
                    (PENDING_NEW_CHAT_CONV_ID,),
                ).fetchall()
            finally:
                conn.close()
        cp_by_id = {str(r["conv_id"]): r for r in cp_rows}
        seen: set[str] = set()
        for r in cc_rows:
            cid = str(r["conv_id"])
            seen.add(cid)
            cp = cp_by_id.get(cid)
            cc_t = _clean_conv_title(r["title"])
            cc_s = _norm_title_source(r["title_source"])
            cp_t = _clean_conv_title(cp["title"]) if cp is not None else ""
            cp_s = _norm_title_source(cp["title_source"]) if cp is not None else ""
            disp, _ = _resolve_display_title(cid, cp_t, cp_s, cc_t, cc_s)
            titles: list[str] = []
            for cand in (disp, cc_t, cp_t):
                if cand and not _is_raw_conv_id(cand, cid) and cand not in titles:
                    titles.append(cand)
            if titles:
                ep = max(
                    float(r["updated_epoch"] or 0.0),
                    float(cp["updated_epoch"] or 0.0) if cp is not None else 0.0,
                )
                entries.append({"conv_id": cid, "titles": titles, "updated_epoch": ep})
        for r in cp_rows:
            cid = str(r["conv_id"])
            if cid in seen:
                continue
            cp_t = _clean_conv_title(r["title"])
            if cp_t and not _is_raw_conv_id(cp_t, cid):
                entries.append(
                    {
                        "conv_id": cid,
                        "titles": [cp_t],
                        "updated_epoch": float(r["updated_epoch"] or 0.0),
                    }
                )
    except Exception:
        return []

    with _CATALOG_TITLE_INDEX_LOCK:
        _CATALOG_TITLE_INDEX_CACHE = (db_key, now, entries)
    return entries


_GENERIC_WINDOW_TITLES = frozenset({"", "gemini", "google gemini", "新对话", "new chat"})
_WINDOW_TITLE_PREFIXES = ("Gemini - ", "Gemini — ", "Gemini – ")


def extract_active_chat_title(window_title: str) -> str:
    """Strip 'Gemini - ' prefix from AXWindow title; return '' for bare generic titles ('Gemini'/'新对话'/'New chat')."""
    raw = _clean_conv_title(window_title)
    if not raw:
        return ""
    for pref in _WINDOW_TITLE_PREFIXES:
        if raw.startswith(pref):
            raw = raw[len(pref) :].strip()
            break
    if raw.casefold() in _GENERIC_WINDOW_TITLES:
        return ""
    return raw


def match_active_conv_id(
    window_title: str,
    catalog_entries: list[dict[str, Any]],
    *,
    last_active_conv_id: str = "",
    last_active_ts: float = 0.0,
    busy_conv_ids: set[str] | list[str] | tuple[str, ...] = (),
    fallback_conv_id: str = "",
    now_epoch: float | None = None,
) -> str:
    """Resolve active_conv_id (<0.2ms) from AX window title + catalog title index + bridge live state.

    Precedence:
    1. Non-generic AX active_chat_title matched against ALL catalog titles:
       exact (tier 3) -> prefix (tier 2, min len 4) -> substring (tier 1, min len 4),
       tie-broken by last_active_conv_id, busy state, recency, and closest length.
    2. Generic bare title ('Gemini'/'新对话'/'New chat'): returns recent/busy last_active_conv_id
       only during Turn-1 window (busy or age <= 15s), else ''.
    3. Empty/absent window_title: falls back to bridge last_active_conv_id, then fallback_conv_id.
    """
    now = time.time() if now_epoch is None else float(now_epoch)
    raw_win = _clean_conv_title(window_title)
    active_chat_title = extract_active_chat_title(raw_win)
    canon_last = canonicalize_conv_id(last_active_conv_id) if last_active_conv_id else ""
    busy_set = {canonicalize_conv_id(str(c)) for c in busy_conv_ids if str(c or "").strip()}

    if active_chat_title:
        needle = " ".join(active_chat_title.split()).casefold()
        best_key: tuple[int, int, int, float, int] | None = None
        best_cid = ""
        for entry in catalog_entries:
            cid = str(entry.get("conv_id") or "")
            if not cid:
                continue
            ep = float(entry.get("updated_epoch") or 0.0)
            titles = entry.get("titles") or ()
            for raw_cand in titles:
                cand = " ".join(str(raw_cand or "").split()).casefold()
                if not cand:
                    continue
                tier = 0
                if cand == needle:
                    tier = 3
                else:
                    min_len = min(len(cand), len(needle))
                    if min_len >= 4:
                        if cand.startswith(needle) or needle.startswith(cand):
                            tier = 2
                        elif needle in cand or cand in needle:
                            tier = 1
                if tier == 0:
                    continue
                key = (
                    tier,
                    1 if (canon_last and cid == canon_last) else 0,
                    1 if (cid in busy_set) else 0,
                    ep,
                    -abs(len(cand) - len(needle)),
                )
                if best_key is None or key > best_key:
                    best_key = key
                    best_cid = cid
        if best_cid:
            return best_cid
        # Non-generic title didn't match catalog (e.g. brand-new Turn 1 or unsynced chat):
        if canon_last and (canon_last in busy_set or (last_active_ts > 0.0 and (now - last_active_ts) <= 60.0)):
            return canon_last
        return ""

    # Bare generic window title ('Gemini' / '新对话' / 'New chat')
    if raw_win:
        if canon_last and (canon_last in busy_set or (last_active_ts > 0.0 and (now - last_active_ts) <= 15.0)):
            return canon_last
        return ""

    # No window title available at all
    if canon_last:
        return canon_last
    if fallback_conv_id:
        return canonicalize_conv_id(fallback_conv_id)
    return ""


def get_overlay_tree_snapshot(
    *,
    conv_id: str = "",
    include_archived: bool = False,
    project_param: str = "",
    active_conv_id: str = "",
    window_title: str = "",
    last_active_conv_id: str = "",
    last_active_ts: float = 0.0,
    busy_conv_ids: set[str] | list[str] | tuple[str, ...] = (),
    unassigned_limit: int = 30,
    catalog_limit: int = 120,
    include_legacy_lists: bool = True,
    refresh_git_dirty: bool = True,
) -> dict[str, Any]:
    """Single-connection fast multi-project tree snapshot for GET /api/overlay/state."""
    global _CATALOG_TITLE_INDEX_CACHE
    store = _load_chatinfo_cache()
    store_readable = bool(store["readable"])
    uuid_to_robin: dict[str, str] = store["uuid_to_robin"] if store_readable else {}
    robin_to_uuid: dict[str, str] = store["robin_to_uuid"] if store_readable else {}
    live_ids: frozenset[str] = store["live_ids"] if store_readable else frozenset()
    store_can_prune = bool(store_readable and store["row_count"] > 0)

    def _chat_uuid_fast(cid: str) -> str:
        if not store_readable or not cid or cid == PENDING_NEW_CHAT_CONV_ID or not cid.startswith("c_"):
            return ""
        canon = str(uuid_to_robin.get(cid) or cid)
        mapped = str(robin_to_uuid.get(canon) or "")
        if mapped:
            return mapped
        return cid if cid in live_ids else ""

    def _fetch_all_once() -> tuple[
        dict[str, str],
        list[sqlite3.Row],
        list[sqlite3.Row],
        list[sqlite3.Row],
        list[sqlite3.Row],
    ]:
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                ws_rows = conn.execute(
                    """
                    SELECT key, value FROM workspace_state
                    WHERE key IN ('active_project', 'sidebar_selected_project', 'last_scan_epoch')
                    """
                ).fetchall()
                ws = {str(r["key"]): str(r["value"] or "") for r in ws_rows}
                proj_rows = conn.execute("SELECT * FROM projects_registry").fetchall()
                todo_rows = conn.execute(
                    """
                    SELECT id, project, title, status, priority
                    FROM project_todos
                    WHERE status != 'done'
                    ORDER BY
                        CASE status
                            WHEN 'in_progress' THEN 0
                            WHEN 'pending' THEN 1
                            ELSE 2
                        END,
                        priority ASC,
                        id ASC
                    """
                ).fetchall()
                cp_rows = conn.execute(
                    """
                    SELECT conv_id, project_slug, updated_epoch, title, title_source, is_deleted
                    FROM conv_projects
                    """
                ).fetchall()
                cc_rows = conn.execute(
                    """
                    SELECT conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted
                    FROM conv_catalog
                    """
                ).fetchall()

                # Fast zero-write check for whether alias/shadow/ghost reconciliation is needed
                needs_reconcile = False
                if uuid_to_robin:
                    for r in cp_rows:
                        cid_r = str(r["conv_id"])
                        if cid_r != PENDING_NEW_CHAT_CONV_ID:
                            mapped = uuid_to_robin.get(cid_r)
                            if mapped and mapped != cid_r:
                                needs_reconcile = True
                                break
                    if not needs_reconcile:
                        for r in cc_rows:
                            cid_r = str(r["conv_id"])
                            mapped = uuid_to_robin.get(cid_r)
                            if mapped and mapped != cid_r:
                                needs_reconcile = True
                                break
                if not needs_reconcile:
                    active_cc_map = {
                        str(r["conv_id"]): r for r in cc_rows if int(r["is_deleted"] or 0) == 0
                    }
                    cutoff = time.time() - _GHOST_MIN_AGE_SECONDS
                    for r in cp_rows:
                        cid_r = str(r["conv_id"])
                        if cid_r == PENDING_NEW_CHAT_CONV_ID or int(r["is_deleted"] or 0) != 0:
                            continue
                        cp_t = _clean_conv_title(r["title"])
                        cp_s = _norm_title_source(r["title_source"])
                        cc_r = active_cc_map.get(cid_r)
                        if cp_s == "" and cp_t:
                            if _is_raw_conv_id(cp_t, cid_r):
                                needs_reconcile = True
                                break
                            if cc_r is not None:
                                cc_t = _clean_conv_title(cc_r["title"])
                                cc_s = _norm_title_source(cc_r["title_source"])
                                if cc_t and not _is_raw_conv_id(cc_t, cid_r) and (cc_s == "catalog" or cp_t != cc_t):
                                    needs_reconcile = True
                                    break
                        if store_can_prune and cc_r is None:
                            ep = float(r["updated_epoch"] or 0.0)
                            if ep < cutoff and cid_r not in live_ids:
                                needs_reconcile = True
                                break

                if needs_reconcile:
                    reconcile_conv_aliases_and_ghosts(conn)
                    cp_rows = conn.execute(
                        """
                        SELECT conv_id, project_slug, updated_epoch, title, title_source, is_deleted
                        FROM conv_projects
                        """
                    ).fetchall()
                    cc_rows = conn.execute(
                        """
                        SELECT conv_id, title, is_agent_chat, updated_epoch, title_source, is_deleted
                        FROM conv_catalog
                        """
                    ).fetchall()

                return ws, proj_rows, todo_rows, cp_rows, cc_rows
            finally:
                conn.close()

    ws, proj_rows, todo_rows, cp_rows, cc_rows = _fetch_all_once()

    active_slug = ws.get("active_project", "").strip() or None
    sidebar_slug = ws.get("sidebar_selected_project", "").strip() or None

    # Group open todos per project
    todos_by_proj: dict[str, list[dict[str, Any]]] = {}
    for tr in todo_rows:
        pslug = str(tr["project"])
        lst = todos_by_proj.setdefault(pslug, [])
        if len(lst) < 50:
            lst.append(
                {
                    "id": int(tr["id"]),
                    "status": str(tr["status"]),
                    "title": str(tr["title"])[:80],
                    "priority": int(tr["priority"]),
                }
            )
    open_todo_counts: dict[str, int] = {}
    for tr in todo_rows:
        pslug = str(tr["project"])
        open_todo_counts[pslug] = open_todo_counts.get(pslug, 0) + 1

    # Hydrate all registered projects
    proj_by_slug: dict[str, dict[str, Any]] = {}
    proj_by_lower: dict[str, dict[str, Any]] = {}
    for r in proj_rows:
        slug = str(r["slug"])
        root_path = str(r["root_path"])
        meta = _parse_meta(r["meta_json"])
        recent = meta.get("recent_files")
        recent_files = [str(x) for x in recent[:5]] if isinstance(recent, list) else []
        exists = os.path.isdir(root_path)
        stored_branch = str(r["git_branch"] or "")
        git_branch = _read_git_branch_cached(root_path, stored_branch) if exists else stored_branch
        rec: dict[str, Any] = {
            "slug": slug,
            "root_path": root_path,
            "source": str(r["source"]),
            "display_name": str(r["display_name"] or slug),
            "stack": str(r["stack"] or ""),
            "git_branch": git_branch,
            "git_dirty_count": _get_git_dirty_cached(root_path) if exists else None,
            "worktree_of": str(meta.get("worktree_of") or ""),
            "pinned": bool(r["pinned"]),
            "archived": bool(r["archived"]),
            "active": bool(active_slug and slug == active_slug),
            "exists": exists,
            "is_empty_skeleton": bool(meta.get("is_empty_skeleton", False)),
            "last_used_epoch": float(r["last_used_epoch"] or 0.0),
            "created_epoch": float(r["created_epoch"] or 0.0),
            "open_todos": int(open_todo_counts.get(slug, 0)),
            "last_verify": meta.get("last_verify"),
            "recent_files": recent_files,
            "chat_count": 0,
            "busy_count": 0,
            "chats": [],
            "todos": todos_by_proj.get(slug, []),
        }
        proj_by_slug[slug] = rec
        proj_by_lower[slug.lower()] = rec

    def _lookup_proj(raw_slug: str | None) -> dict[str, Any] | None:
        raw = (raw_slug or "").strip().strip("/")
        if not raw:
            return None
        norm = _norm_project(raw)
        rec = proj_by_slug.get(raw) or proj_by_slug.get(norm)
        if rec is None:
            rec = proj_by_lower.get(raw.lower()) or proj_by_lower.get(norm.lower())
        if rec is None or not rec.get("exists"):
            return None
        return rec

    # Index active conv_projects and conv_catalog rows
    active_cp_rows = [r for r in cp_rows if int(r["is_deleted"] or 0) == 0]
    active_cc_rows = [r for r in cc_rows if int(r["is_deleted"] or 0) == 0]
    active_cp_rows.sort(key=lambda r: (-float(r["updated_epoch"] or 0.0), str(r["conv_id"])))
    active_cc_rows.sort(key=lambda r: (-float(r["updated_epoch"] or 0.0), str(r["conv_id"])))

    cp_by_id: dict[str, sqlite3.Row] = {str(r["conv_id"]): r for r in active_cp_rows}
    cc_by_id: dict[str, sqlite3.Row] = {str(r["conv_id"]): r for r in active_cc_rows}

    conv_bindings = {
        str(r["conv_id"]): str(r["project_slug"])
        for r in active_cp_rows
        if str(r["conv_id"]).strip() and str(r["project_slug"]).strip()
    }

    canon_conv_id = canonicalize_conv_id(conv_id) if conv_id else ""
    canon_active = canonicalize_conv_id(active_conv_id) if active_conv_id else ""
    busy_set = {canonicalize_conv_id(str(c)) for c in busy_conv_ids if str(c or "").strip()}

    # Build briefs for bound_project, active_project, selected_project without extra DB queries
    bound_slug = ""
    if canon_conv_id:
        bound_slug = conv_bindings.get(canon_conv_id, "")
        if not bound_slug and conv_id != canon_conv_id:
            bound_slug = conv_bindings.get(conv_id, "")
        if not bound_slug:
            alt_u = get_chat_uuid_for_conv(canon_conv_id)
            if alt_u:
                bound_slug = conv_bindings.get(alt_u, "")
    bound_rec = _lookup_proj(bound_slug) if bound_slug else None
    bound_project = _brief_from_project_record(bound_rec) if bound_rec is not None else None

    active_rec = _lookup_proj(active_slug) if active_slug else None
    active_project = _brief_from_project_record(active_rec) if active_rec is not None else None

    selected_rec = _lookup_proj(project_param) if project_param else None
    if selected_rec is None and sidebar_slug:
        selected_rec = _lookup_proj(sidebar_slug)
    if selected_rec is None and active_rec is not None:
        selected_rec = active_rec
    selected_project = _brief_from_project_record(selected_rec) if selected_rec is not None else None
    selected_slug = str(selected_project["slug"]) if selected_project is not None else ""

    # Populate per-project chats and refresh title index cache
    title_index_entries: list[dict[str, Any]] = []
    seen_title_ids: set[str] = set()
    chats_by_project: dict[str, list[dict[str, Any]]] = {}

    for r in active_cp_rows:
        cid = str(r["conv_id"])
        if cid == PENDING_NEW_CHAT_CONV_ID:
            continue
        pslug = str(r["project_slug"])
        cc = cc_by_id.get(cid)
        cp_t = _clean_conv_title(r["title"])
        cp_s = _norm_title_source(r["title_source"])
        cc_t = _clean_conv_title(cc["title"]) if cc is not None else ""
        cc_s = _norm_title_source(cc["title_source"]) if cc is not None else ""
        title, title_src = _resolve_display_title(cid, cp_t, cp_s, cc_t, cc_s)
        ep = max(float(r["updated_epoch"] or 0.0), float(cc["updated_epoch"] or 0.0) if cc is not None else 0.0)
        chat_item = {
            "conv_id": cid,
            "chat_uuid": _chat_uuid_fast(cid),
            "project_slug": pslug,
            "title": title,
            "title_source": title_src,
            "is_agent_chat": bool(cc["is_agent_chat"]) if cc is not None else False,
            "is_busy": cid in busy_set,
            "is_active": bool(canon_active and cid == canon_active),
            "updated_epoch": ep,
        }
        chats_by_project.setdefault(pslug, []).append(chat_item)

        seen_title_ids.add(cid)
        idx_titles: list[str] = []
        for cand in (title, cc_t, cp_t):
            if cand and not _is_raw_conv_id(cand, cid) and cand not in idx_titles:
                idx_titles.append(cand)
        if idx_titles:
            title_index_entries.append({"conv_id": cid, "titles": idx_titles, "updated_epoch": ep})

    for pslug, clist in chats_by_project.items():
        clist.sort(key=lambda c: (-float(c["updated_epoch"]), str(c["conv_id"])))
        prec = proj_by_slug.get(pslug)
        if prec is not None:
            prec["chats"] = clist
            prec["chat_count"] = len(clist)
            prec["busy_count"] = sum(1 for c in clist if c["is_busy"])

    # Unassigned chats (top unassigned_limit non-deleted catalog rows not in active conv_projects)
    unassigned_chats: list[dict[str, Any]] = []
    available_chats: list[dict[str, Any]] = []
    max_unassigned = max(1, int(unassigned_limit))
    max_catalog = max(1, int(catalog_limit))
    for r in active_cc_rows:
        cid = str(r["conv_id"])
        cp = cp_by_id.get(cid)
        cc_t = _clean_conv_title(r["title"])
        cc_s = _norm_title_source(r["title_source"])
        cp_t = _clean_conv_title(cp["title"]) if cp is not None else ""
        cp_s = _norm_title_source(cp["title_source"]) if cp is not None else ""
        title, title_src = _resolve_display_title(cid, cp_t, cp_s, cc_t, cc_s)
        ep = float(r["updated_epoch"] or 0.0)
        chat_uuid = _chat_uuid_fast(cid)
        is_agent = bool(r["is_agent_chat"])
        is_busy = cid in busy_set
        is_active = bool(canon_active and cid == canon_active)
        bound_p = str(cp["project_slug"]).strip() if cp is not None and str(cp["project_slug"]).strip() else None

        if cid not in seen_title_ids:
            seen_title_ids.add(cid)
            idx_titles = []
            for cand in (title, cc_t):
                if cand and not _is_raw_conv_id(cand, cid) and cand not in idx_titles:
                    idx_titles.append(cand)
            if idx_titles:
                title_index_entries.append({"conv_id": cid, "titles": idx_titles, "updated_epoch": ep})

        is_hidden_noise = (
            not is_active
            and (cc_s in ("ephemeral", "subagent") or title.strip() in _EPHEMERAL_ERROR_TITLES)
        )
        if bound_p is None and not is_hidden_noise and len(unassigned_chats) < max_unassigned:
            unassigned_chats.append(
                {
                    "conv_id": cid,
                    "chat_uuid": chat_uuid,
                    "project_slug": None,
                    "title": title,
                    "title_source": title_src,
                    "is_agent_chat": is_agent,
                    "is_busy": is_busy,
                    "is_active": is_active,
                    "updated_epoch": ep,
                }
            )
        if include_legacy_lists and len(available_chats) < max_catalog:
            available_chats.append(
                {
                    "conv_id": cid,
                    "chat_uuid": chat_uuid,
                    "title": title,
                    "title_source": title_src,
                    "is_agent_chat": is_agent,
                    "bound_project": bound_p,
                    "is_busy": is_busy,
                    "is_active": is_active,
                    "updated_epoch": ep,
                }
            )

    with _CATALOG_TITLE_INDEX_LOCK:
        _CATALOG_TITLE_INDEX_CACHE = (str(get_memory_db_path()), time.monotonic(), title_index_entries)

    # Resolve active_conv_id in-memory (<0.1ms) if caller didn't pre-supply an explicit one
    if not canon_active and (window_title or last_active_conv_id or conv_id):
        canon_active = match_active_conv_id(
            window_title,
            title_index_entries,
            last_active_conv_id=last_active_conv_id,
            last_active_ts=last_active_ts,
            busy_conv_ids=busy_set,
            fallback_conv_id=conv_id,
        )
        if canon_active:
            for clist in chats_by_project.values():
                for c in clist:
                    c["is_active"] = c["conv_id"] == canon_active
            for c in unassigned_chats:
                c["is_active"] = c["conv_id"] == canon_active
            for c in available_chats:
                c["is_active"] = c["conv_id"] == canon_active

    # Filter & sort projects
    projects_out = [
        p for p in proj_by_slug.values() if include_archived or not p["archived"]
    ]
    projects_out.sort(
        key=lambda x: (
            not x["pinned"],
            not x["active"],
            -float(x["last_used_epoch"]),
            x["slug"].lower(),
        )
    )

    # Schedule non-blocking background git_dirty_count refresh for pinned + top-10 recently-used/bound git repos
    if refresh_git_dirty:
        dirty_candidates: list[str] = []
        seen_dirty: set[str] = set()
        for p in projects_out:
            if p["pinned"] and p["exists"] and p["git_branch"]:
                rp = str(p["root_path"])
                if rp not in seen_dirty:
                    seen_dirty.add(rp)
                    dirty_candidates.append(rp)
        recent_non_pinned = sorted(
            (p for p in projects_out if not p["pinned"] and p["exists"] and p["git_branch"]),
            key=lambda x: (not x["active"], x["chat_count"] == 0, -float(x["last_used_epoch"])),
        )
        for p in recent_non_pinned[:10]:
            rp = str(p["root_path"])
            if rp not in seen_dirty:
                seen_dirty.add(rp)
                dirty_candidates.append(rp)
        _schedule_git_dirty_refresh(dirty_candidates)

    target_slug = selected_slug or str((bound_project or active_project or {}).get("slug") or "")
    top_todos = list(todos_by_proj.get(target_slug, [])) if target_slug else []

    dedup_busy: list[str] = []
    seen_busy: set[str] = set()
    for c in busy_conv_ids:
        sc = str(c or "").strip()
        if not sc:
            continue
        ccid = canonicalize_conv_id(sc)
        if ccid and ccid not in seen_busy:
            seen_busy.add(ccid)
            dedup_busy.append(ccid)

    out: dict[str, Any] = {
        "ok": True,
        "conv_id": conv_id,
        "active_conv_id": canon_active,
        "busy_conv_ids": dedup_busy,
        "bound_project": bound_project,
        "active_project": active_project,
        "selected_project": selected_project,
        "projects": projects_out,
        "unassigned_chats": unassigned_chats,
        "todos": top_todos,
        "conv_bindings": conv_bindings,
    }
    if include_legacy_lists:
        out["project_chats"] = list(chats_by_project.get(selected_slug, [])) if selected_slug else []
        out["available_chats"] = available_chats
    _maybe_schedule_stale_workspace_archive(max_age_days=7)
    return out


_STALE_ARCHIVE_LOCK = threading.Lock()
_STALE_ARCHIVE_INTERVAL_SEC = 6 * 3600.0
_STALE_ARCHIVE_LAST_RUN: dict[str, float] = {}
_STALE_ARCHIVE_INFLIGHT: set[str] = set()


def _run_stale_archive_worker(db_key: str, max_age_days: int) -> None:
    try:
        try:
            cur_db = str(get_memory_db_path().resolve())
        except OSError:
            return
        if cur_db != db_key or not Path(db_key).is_file():
            return
        archive_stale_workspace_projects(max_age_days=max_age_days)
    except Exception:
        pass
    finally:
        with _STALE_ARCHIVE_LOCK:
            _STALE_ARCHIVE_LAST_RUN[db_key] = time.monotonic()
            _STALE_ARCHIVE_INFLIGHT.discard(db_key)


def _maybe_schedule_stale_workspace_archive(max_age_days: int = 7) -> bool:
    """Throttled, non-blocking DB-only stale-workspace archival pass (at most once per 6h per DB)."""
    try:
        db_path = get_memory_db_path().resolve()
    except OSError:
        return False
    if not db_path.is_file():
        return False
    db_key = str(db_path)
    now = time.monotonic()
    with _STALE_ARCHIVE_LOCK:
        if db_key in _STALE_ARCHIVE_INFLIGHT:
            return False
        last = _STALE_ARCHIVE_LAST_RUN.get(db_key)
        if last is not None and (now - last) < _STALE_ARCHIVE_INTERVAL_SEC:
            return False
        if len(_STALE_ARCHIVE_LAST_RUN) > 128:
            _STALE_ARCHIVE_LAST_RUN.clear()
        _STALE_ARCHIVE_INFLIGHT.add(db_key)
        _STALE_ARCHIVE_LAST_RUN[db_key] = now
    try:
        t = threading.Thread(
            target=_run_stale_archive_worker,
            args=(db_key, max_age_days),
            name="fhm-stale-archive",
            daemon=True,
        )
        t.start()
        return True
    except Exception:
        with _STALE_ARCHIVE_LOCK:
            _STALE_ARCHIVE_INFLIGHT.discard(db_key)
        return False


def archive_stale_workspace_projects(max_age_days: int = 7) -> dict[str, Any]:
    """DB-only auto-archive of stale, unpinned, unbound workspace projects (never deletes disk files)."""
    days = max(0, int(max_age_days))
    cutoff = time.time() - (days * 86400.0)
    archived_slugs: list[str] = []
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            active_row = conn.execute(
                "SELECT value FROM workspace_state WHERE key = 'active_project' LIMIT 1"
            ).fetchone()
            active_slug = str(active_row["value"]).strip() if active_row and active_row["value"] else ""

            bound_slugs = {
                _norm_project(str(r["project_slug"]))
                for r in conn.execute(
                    "SELECT DISTINCT project_slug FROM conv_projects WHERE is_deleted = 0 AND project_slug != ''"
                ).fetchall()
            }
            if active_slug:
                bound_slugs.add(_norm_project(active_slug))

            rows = conn.execute(
                """
                SELECT slug, last_used_epoch
                FROM projects_registry
                WHERE source = 'workspace'
                  AND pinned = 0
                  AND archived = 0
                  AND (last_used_epoch <= 0 OR last_used_epoch < ?)
                ORDER BY slug ASC
                """,
                (cutoff,),
            ).fetchall()
            for r in rows:
                slug = str(r["slug"])
                if _norm_project(slug) in bound_slugs or slug in bound_slugs:
                    continue
                conn.execute("UPDATE projects_registry SET archived = 1 WHERE slug = ?", (slug,))
                archived_slugs.append(slug)
            if archived_slugs:
                conn.commit()
        finally:
            conn.close()
    return {
        "ok": True,
        "max_age_days": days,
        "archived_count": len(archived_slugs),
        "archived_slugs": archived_slugs,
    }
