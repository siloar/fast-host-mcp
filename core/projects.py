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
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from core.memory import _MEM_LOCK, _connect, _norm_project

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
    """Reset _project_context TTL and emit a global event if core.workspace is already loaded."""
    ws_mod = sys.modules.get("core.workspace")
    if ws_mod is None:
        return
    try:
        ws_mod.reset_project_context_ttl()
    except Exception:
        pass
    try:
        if slug:
            ws_mod._push_project_event(
                "__global__",
                "active_project_changed",
                f"Active project switched to '{slug}' ({root_path})",
                slug=slug,
                root_path=root_path,
                source=source,
            )
        else:
            ws_mod._push_project_event(
                "__global__",
                "active_project_cleared",
                "Active project cleared",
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
            not x["active"],
            not x["pinned"],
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


def register_workspace_dir(proj_dir: Path, slug: str, source: str = "workspace") -> None:
    """Upsert a workspace project directory into projects_registry (fail-silent helper)."""
    try:
        rp = proj_dir.resolve()
        if not rp.is_dir():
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
    register_workspace_dir(rp, clean_slug, source=source)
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
) -> bool:
    """Update last_used_epoch and optionally record a recent edited file or last_verify summary."""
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
                    "SELECT slug, meta_json FROM projects_registry WHERE slug = ? OR slug = ? LIMIT 1",
                    (raw, norm),
                ).fetchone()
                if row is None:
                    return False
                target_slug = str(row["slug"])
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

    with _MEM_LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT meta_json FROM projects_registry WHERE slug = ?", (target_slug,)).fetchone()
            meta = _parse_meta(row["meta_json"] if row else "{}")
            meta["worktree_of"] = git_info["worktree_of"]
            conn.execute(
                """
                UPDATE projects_registry
                SET stack = ?, git_branch = ?, last_used_epoch = ?, meta_json = ?
                WHERE slug = ?
                """,
                (
                    stack,
                    git_info["branch"],
                    now,
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                    target_slug,
                ),
            )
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
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM project_todos WHERE project = ? AND status != 'done'",
                (target_slug,),
            ).fetchone()
            open_todos = int(cnt_row["cnt"]) if cnt_row else 0
            conn.commit()
        finally:
            conn.close()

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


def _clean_conv_title(title: Any) -> str:
    if title is None:
        return ""
    return str(title).replace("\r", " ").replace("\n", " ").strip()[:200]


def _ensure_conv_projects_table(conn: sqlite3.Connection) -> None:
    """Idempotently ensure conv_projects (with title) and conv_catalog tables exist in memory_index.db."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conv_projects (
            conv_id TEXT PRIMARY KEY,
            project_slug TEXT NOT NULL,
            updated_epoch REAL NOT NULL,
            title TEXT NOT NULL DEFAULT ''
        )
        """
    )
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_projects)").fetchall()}
    if "title" not in cols:
        conn.execute("ALTER TABLE conv_projects ADD COLUMN title TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conv_catalog (
            conv_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            is_agent_chat INTEGER NOT NULL DEFAULT 0,
            updated_epoch REAL NOT NULL DEFAULT 0
        )
        """
    )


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
                cur = conn.execute("DELETE FROM workspace_state WHERE key = 'sidebar_selected_project'")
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

    res = resolve_registered_project(raw_slug, allow_lazy_scan=True, fuzzy_threshold=0.80)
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
                INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, title)
                VALUES (?, ?, ?, '')
                ON CONFLICT(conv_id) DO UPDATE SET
                    project_slug = excluded.project_slug,
                    updated_epoch = excluded.updated_epoch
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


def upsert_conv_catalog(items: list[dict[str, Any]]) -> int:
    """Upsert known conversation metadata into conv_catalog, preserving non-empty / newer titles."""
    if not isinstance(items, list) or not items:
        return 0
    now = time.time()
    cleaned: list[tuple[str, str, int, float]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("conv_id") or "").strip()
        if not cid or not cid.startswith("c_") or len(cid) > 128:
            continue
        if any(ch in cid for ch in ("\r", "\n", "\x00")):
            continue
        title = _clean_conv_title(item.get("title"))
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
        cleaned.append((cid, title, is_agent, ts))

    if not cleaned:
        return 0

    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            conn.executemany(
                """
                INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(conv_id) DO UPDATE SET
                    title = CASE
                        WHEN excluded.title = '' THEN conv_catalog.title
                        WHEN conv_catalog.title = '' THEN excluded.title
                        WHEN excluded.updated_epoch >= conv_catalog.updated_epoch THEN excluded.title
                        ELSE conv_catalog.title
                    END,
                    is_agent_chat = MAX(conv_catalog.is_agent_chat, excluded.is_agent_chat),
                    updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch)
                """,
                cleaned,
            )
            conn.commit()
        finally:
            conn.close()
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
) -> dict[str, Any]:
    """Bind a conversation ID (including '__pending_new_chat__') to a registered project."""
    cid = (conv_id or "").strip()
    if not cid:
        return {"ok": False, "code": "invalid_conv_id", "error": "conv_id is required."}
    raw_slug = (slug or "").strip()
    if not raw_slug:
        return {"ok": False, "code": "invalid_slug", "error": "slug is required to bind a project."}

    res = resolve_registered_project(raw_slug, allow_lazy_scan=True, fuzzy_threshold=0.80)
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
    now = time.time()
    persisted_title = clean_title
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            conn.execute(
                """
                INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, title)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(conv_id) DO UPDATE SET
                    project_slug = excluded.project_slug,
                    updated_epoch = excluded.updated_epoch,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE conv_projects.title END
                """,
                (cid, target_slug, now, clean_title),
            )
            if cid.startswith("c_") and len(cid) <= 128 and clean_title and not any(ch in cid for ch in ("\r", "\n", "\x00")):
                conn.execute(
                    """
                    INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch)
                    VALUES (?, ?, 0, ?)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        title = CASE
                            WHEN excluded.title = '' THEN conv_catalog.title
                            WHEN conv_catalog.title = '' THEN excluded.title
                            WHEN excluded.updated_epoch >= conv_catalog.updated_epoch THEN excluded.title
                            ELSE conv_catalog.title
                        END,
                        updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch)
                    """,
                    (cid, clean_title, now),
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
        "project": brief,
    }


def rename_conversation_title(conv_id: str, title: str) -> dict[str, Any]:
    """Update a conversation's title in both conv_projects and conv_catalog."""
    cid = (conv_id or "").strip()
    if not cid:
        return {"ok": False, "code": "invalid_conv_id", "error": "conv_id is required."}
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
            cur_p = conn.execute(
                "UPDATE conv_projects SET title = ?, updated_epoch = ? WHERE conv_id = ?",
                (clean_title, now, cid),
            )
            updated_binding = cur_p.rowcount > 0
            if cid.startswith("c_") and len(cid) <= 128 and not any(ch in cid for ch in ("\r", "\n", "\x00")):
                conn.execute(
                    """
                    INSERT INTO conv_catalog(conv_id, title, is_agent_chat, updated_epoch)
                    VALUES (?, ?, 0, ?)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        title = excluded.title,
                        updated_epoch = MAX(conv_catalog.updated_epoch, excluded.updated_epoch)
                    """,
                    (cid, clean_title, now),
                )
                updated_catalog = True
            else:
                cur_c = conn.execute(
                    "UPDATE conv_catalog SET title = ?, updated_epoch = MAX(updated_epoch, ?) WHERE conv_id = ?",
                    (clean_title, now, cid),
                )
                updated_catalog = cur_c.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    return {
        "ok": True,
        "conv_id": cid,
        "title": clean_title,
        "updated_binding": updated_binding,
        "updated_catalog": updated_catalog,
    }


def unbind_conversation_project(conv_id: str) -> dict[str, Any]:
    """Remove any per-conversation project binding for conv_id."""
    cid = (conv_id or "").strip()
    if not cid:
        return {"ok": False, "code": "invalid_conv_id", "error": "conv_id is required."}
    removed = False
    with _MEM_LOCK:
        conn = _connect()
        try:
            _ensure_conv_projects_table(conn)
            cur = conn.execute("DELETE FROM conv_projects WHERE conv_id = ?", (cid,))
            removed = cur.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "conv_id": cid, "unbound": removed, "cleared": removed}


def get_conversation_project(conv_id: str) -> dict[str, Any] | None:
    """Return the full registered project record bound to conv_id if it exists on disk, else None."""
    cid = (conv_id or "").strip()
    if not cid:
        return None
    slug = ""
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                row = conn.execute(
                    "SELECT project_slug FROM conv_projects WHERE conv_id = ? LIMIT 1",
                    (cid,),
                ).fetchone()
            finally:
                conn.close()
        if row and str(row["project_slug"]).strip():
            slug = str(row["project_slug"]).strip()
    except Exception:
        return None
    if not slug:
        return None
    rec = get_project(slug)
    if rec is None or not rec.get("exists"):
        return None
    return rec


def list_conversation_projects() -> dict[str, str]:
    """Return a {conv_id: project_slug} mapping for all bound conversations."""
    try:
        with _MEM_LOCK:
            conn = _connect()
            try:
                _ensure_conv_projects_table(conn)
                rows = conn.execute(
                    "SELECT conv_id, project_slug FROM conv_projects ORDER BY updated_epoch DESC, conv_id ASC"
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
    """Return all real conversations bound to slug, joined with conv_catalog for effective title and ordering."""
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
                        CASE
                            WHEN TRIM(COALESCE(cp.title, '')) != '' THEN TRIM(cp.title)
                            WHEN TRIM(COALESCE(cc.title, '')) != '' THEN TRIM(cc.title)
                            ELSE cp.conv_id
                        END AS title,
                        COALESCE(cc.is_agent_chat, 0) AS is_agent_chat,
                        MAX(COALESCE(cp.updated_epoch, 0), COALESCE(cc.updated_epoch, 0)) AS updated_epoch
                    FROM conv_projects cp
                    LEFT JOIN conv_catalog cc ON cc.conv_id = cp.conv_id
                    WHERE cp.project_slug = ?
                      AND cp.conv_id != ?
                    ORDER BY MAX(COALESCE(cp.updated_epoch, 0), COALESCE(cc.updated_epoch, 0)) DESC, cp.conv_id ASC
                    LIMIT ?
                    """,
                    (target_slug, PENDING_NEW_CHAT_CONV_ID, lim),
                ).fetchall()
            finally:
                conn.close()
        return [
            {
                "conv_id": str(r["conv_id"]),
                "project_slug": str(r["project_slug"]),
                "title": str(r["title"]),
                "is_agent_chat": bool(r["is_agent_chat"]),
                "updated_epoch": float(r["updated_epoch"] or 0.0),
            }
            for r in rows
        ]
    except Exception:
        return []


def list_catalog_conversations(limit: int = 120) -> list[dict[str, Any]]:
    """Return known conversations from conv_catalog (LEFT JOINed with conv_projects), newest first."""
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
                        CASE
                            WHEN TRIM(COALESCE(cc.title, '')) != '' THEN TRIM(cc.title)
                            WHEN TRIM(COALESCE(cp.title, '')) != '' THEN TRIM(cp.title)
                            ELSE cc.conv_id
                        END AS title,
                        COALESCE(cc.is_agent_chat, 0) AS is_agent_chat,
                        cp.project_slug AS bound_project,
                        COALESCE(cc.updated_epoch, 0) AS updated_epoch
                    FROM conv_catalog cc
                    LEFT JOIN conv_projects cp ON cp.conv_id = cc.conv_id
                    ORDER BY COALESCE(cc.updated_epoch, 0) DESC, cc.conv_id ASC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            finally:
                conn.close()
        return [
            {
                "conv_id": str(r["conv_id"]),
                "title": str(r["title"]),
                "is_agent_chat": bool(r["is_agent_chat"]),
                "bound_project": (str(r["bound_project"]).strip() or None) if r["bound_project"] is not None else None,
                "updated_epoch": float(r["updated_epoch"] or 0.0),
            }
            for r in rows
        ]
    except Exception:
        return []
