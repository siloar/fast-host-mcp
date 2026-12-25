"""Project resolution, external changes, first-call context and events."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from core.audit import _audit, _redact_text
from core.jobs import _bg_is_running
from core.runtime import (
    _AGENT_FILE_HASHES,
    _AGENT_FILE_MTIMES,
    _BG,
    _CHANNEL_CTX,
    _CP_LOCK,
    _NOTIFIED_EXT_MTIMES,
    WORKSPACES_ROOT,
)


def _resolve_project_dir(project: str, auto_create: bool = True) -> Path | None:
    if not project or not project.strip():
        return None
    slug = project.strip().strip("/")
    if ".." in Path(slug).parts:
        raise ValueError(f"Invalid project slug: {project}")
    if auto_create:
        for sub in ("projects", "ops", "inbox", "links"):
            (WORKSPACES_ROOT / sub).mkdir(parents=True, exist_ok=True)

    if slug.startswith(("projects/", "inbox/", "ops/", "links/")):
        cand = WORKSPACES_ROOT / slug
        if cand.exists():
            real = cand.resolve()
            if auto_create:
                (real / ".scratch").mkdir(parents=True, exist_ok=True)
            return real
        if not auto_create:
            return cand.resolve()
        if auto_create and slug.startswith(("projects/", "inbox/")):
            cand.mkdir(parents=True, exist_ok=True)
            for d in (
                ("src", "assets", "outputs", ".scratch") if slug.startswith("projects/") else ("outputs", ".scratch")
            ):
                (cand / d).mkdir(exist_ok=True)
            if slug.startswith("projects/") and not (cand / "PROJECT.md").exists():
                (cand / "PROJECT.md").write_text(
                    f"# {cand.name}\n\n- Created: {time.strftime('%Y-%m-%d %H:%M:%S')}\n- Layout: `src/` | `assets/` | `outputs/` | `.scratch/`\n",
                    encoding="utf-8",
                )
            return cand.resolve()

    for zone in ("projects", "ops", "links", "inbox"):
        cand = WORKSPACES_ROOT / zone / slug
        if cand.exists():
            real = cand.resolve()
            if auto_create:
                (real / ".scratch").mkdir(parents=True, exist_ok=True)
            return real

    cand = WORKSPACES_ROOT / "projects" / slug
    if auto_create:
        for d in ("src", "assets", "outputs", ".scratch"):
            (cand / d).mkdir(parents=True, exist_ok=True)
        if not (cand / "PROJECT.md").exists():
            (cand / "PROJECT.md").write_text(
                f"# {slug}\n\n- Created: {time.strftime('%Y-%m-%d %H:%M:%S')}\n- Layout: `src/` | `assets/` | `outputs/` | `.scratch/`\n",
                encoding="utf-8",
            )
    return cand.resolve()


def _resolve_scoped_path(raw_path: str, proj_dir: Path | None) -> Path:
    if not raw_path or not raw_path.strip():
        return proj_dir if proj_dir is not None else Path.home()
    expanded = os.path.expanduser(raw_path.strip())
    if not os.path.isabs(expanded):
        base = proj_dir if proj_dir is not None else Path.home()
        return (base / expanded).resolve()
    return Path(expanded).resolve()


_EVENT_LOCK = threading.Lock()
_PROJECT_EVENTS: dict[str, list[dict[str, Any]]] = {}
_BOOTSTRAPPED_PROJECTS: dict[str, float] = {}
_LAST_PROJ_SCAN_NS: dict[str, int] = {}
_PROJECT_CONTEXT_TTL_SEC = 1800.0


def _proj_event_key(proj_dir: Path | None) -> str:
    return str(proj_dir.resolve()) if proj_dir is not None else "__global__"


def _push_project_event(proj_key: str, kind: str, summary: str, **extra: Any) -> None:
    pkey = str(proj_key or "__global__")
    now = time.time()
    ev: dict[str, Any] = {
        "ts": time.strftime("%H:%M:%S", time.localtime(now)),
        "epoch_ms": int(now * 1000),
        "kind": kind,
        "summary": _redact_text(summary, 360),
    }
    for ek, ev_val in extra.items():
        if ev_val is not None:
            ev[ek] = ev_val
    with _EVENT_LOCK:
        bucket = _PROJECT_EVENTS.setdefault(pkey, [])
        bucket.append(ev)
        if len(bucket) > 30:
            del bucket[:-30]
    _audit(f"event.{kind}", summary, project_key=pkey)


def _drain_project_events(proj_dir: Path | None, allow_outside: bool) -> list[dict[str, Any]]:
    keys: list[str] = []
    if proj_dir is not None:
        keys.append(_proj_event_key(proj_dir))
    if allow_outside or proj_dir is None:
        if "__global__" not in keys:
            keys.append("__global__")
    drained: list[dict[str, Any]] = []
    with _EVENT_LOCK:
        for k in keys:
            items = _PROJECT_EVENTS.pop(k, None)
            if items:
                drained.extend(items)
    drained.sort(key=lambda x: int(x.get("epoch_ms", 0)))
    return drained


def _scan_external_file_changes(proj_dir: Path | None) -> None:
    if proj_dir is None or not proj_dir.is_dir():
        return
    rp_root = proj_dir.resolve()
    pkey = str(rp_root)
    prefix = pkey + os.sep

    with _CP_LOCK:
        tracked_items = [
            (k, sha, _AGENT_FILE_MTIMES.get(k, 0)) for k, sha in _AGENT_FILE_HASHES.items() if k.startswith(prefix)
        ]

    for fstr, known_sha, known_mtime in tracked_items:
        fp = Path(fstr)
        if not fp.is_file():
            continue
        try:
            st = fp.stat()
        except OSError:
            continue
        if st.st_size > 5_000_000 or st.st_mtime_ns == known_mtime:
            continue
        with _CP_LOCK:
            if _NOTIFIED_EXT_MTIMES.get(fstr) == st.st_mtime_ns:
                continue
        cur_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
        if cur_sha != known_sha:
            with _CP_LOCK:
                _NOTIFIED_EXT_MTIMES[fstr] = st.st_mtime_ns
            rel = str(fp.relative_to(rp_root))
            _push_project_event(
                pkey,
                "external_file_modified",
                f"外部修改提醒: '{rel}' 在工具调用间隔期被外部修改（如 IDE/编辑器），覆盖前请先 fs(action='read') 合并",
                path=rel,
                disk_sha12=cur_sha[:12],
            )

    with _EVENT_LOCK:
        prev_scan_ns = _LAST_PROJ_SCAN_NS.get(pkey, 0)
    if prev_scan_ns <= 0:
        return

    has_running_bg = any(
        not v.get("internal") and v.get("proj_dir") == pkey and _bg_is_running(v) for v in list(_BG.values())
    )
    if has_running_bg:
        return

    skip_dirs = {
        ".scratch",
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".next",
        ".nuxt",
        "dist",
        "build",
        ".Trash",
        "checkpoints",
    }
    ext_changed: list[str] = []
    visited = 0

    def _walk_shallow(cur_dir: Path, depth: int) -> None:
        nonlocal visited
        if depth > 3 or visited >= 320 or len(ext_changed) >= 6:
            return
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    visited += 1
                    if visited >= 320 or len(ext_changed) >= 6:
                        return
                    nm = entry.name
                    if nm == ".DS_Store":
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if nm not in skip_dirs:
                            _walk_shallow(Path(entry.path), depth + 1)
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if st.st_mtime_ns <= prev_scan_ns + 5_000_000:
                            continue
                        ep = str(Path(entry.path).resolve())
                        with _CP_LOCK:
                            if ep in _AGENT_FILE_HASHES or _NOTIFIED_EXT_MTIMES.get(ep) == st.st_mtime_ns:
                                continue
                            _NOTIFIED_EXT_MTIMES[ep] = st.st_mtime_ns
                        ext_changed.append(str(Path(ep).relative_to(rp_root)))
        except OSError:
            return

    _walk_shallow(rp_root, 1)
    if ext_changed:
        _push_project_event(
            pkey,
            "external_files_added_or_edited",
            f"外部文件变更: 检测到 {len(ext_changed)} 个未追踪项目文件在外部更新 ({', '.join(ext_changed[:5])})",
            files=ext_changed,
        )


def reset_project_context_ttl(channel: str | None = None) -> int:
    """Clear _BOOTSTRAPPED_PROJECTS entries for channel so next call re-injects _project_context."""
    raw_ch = channel if channel is not None else (_CHANNEL_CTX.get() or "local")
    base_ch = str(raw_ch or "local").split(":", 1)[0]
    prefix = f"{base_ch}::"
    removed = 0
    with _EVENT_LOCK:
        for k in [k for k in _BOOTSTRAPPED_PROJECTS if k.startswith(prefix)]:
            _BOOTSTRAPPED_PROJECTS.pop(k, None)
            removed += 1
    return removed


def refresh_project_snapshot(proj_dir: Path | None) -> None:
    """Update tracked file hashes/mtimes and scan baseline for proj_dir without emitting external edit events."""
    if proj_dir is None or not proj_dir.is_dir():
        return
    rp_root = proj_dir.resolve()
    pkey = str(rp_root)
    prefix = pkey + os.sep

    with _CP_LOCK:
        tracked_keys = [k for k in _AGENT_FILE_HASHES if k.startswith(prefix)]

    max_mtime_ns = time.time_ns()
    for fstr in tracked_keys:
        fp = Path(fstr)
        if not fp.is_file():
            with _CP_LOCK:
                _AGENT_FILE_HASHES.pop(fstr, None)
                _AGENT_FILE_MTIMES.pop(fstr, None)
                _NOTIFIED_EXT_MTIMES.pop(fstr, None)
            continue
        try:
            st = fp.stat()
        except OSError:
            continue
        if st.st_mtime_ns > max_mtime_ns:
            max_mtime_ns = st.st_mtime_ns
        with _CP_LOCK:
            known_mtime = _AGENT_FILE_MTIMES.get(fstr, 0)
        if st.st_mtime_ns == known_mtime:
            continue
        new_sha: str | None = None
        if st.st_size <= 5_000_000:
            try:
                new_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
            except OSError:
                continue
        with _CP_LOCK:
            if new_sha is not None:
                _AGENT_FILE_HASHES[fstr] = new_sha
            _AGENT_FILE_MTIMES[fstr] = st.st_mtime_ns
            _NOTIFIED_EXT_MTIMES[fstr] = st.st_mtime_ns

    with _EVENT_LOCK:
        _LAST_PROJ_SCAN_NS[pkey] = max(max_mtime_ns, _LAST_PROJ_SCAN_NS.get(pkey, 0))


def _build_first_call_project_context(
    project: str,
    proj_dir: Path | None,
    base_ch: str,
    force: bool = False,
) -> dict[str, Any] | None:
    if proj_dir is None or not proj_dir.is_dir():
        return None
    rp = proj_dir.resolve()
    bkey = f"{base_ch}::{rp}"
    now = time.time()
    with _EVENT_LOCK:
        last_ts = _BOOTSTRAPPED_PROJECTS.get(bkey, 0.0)
        if not force and last_ts > 0 and (now - last_ts) < _PROJECT_CONTEXT_TTL_SEC:
            return None
        _BOOTSTRAPPED_PROJECTS[bkey] = now

    git_summary = ""
    try:
        gp = subprocess.run(
            ["/usr/bin/git", "-C", str(rp), "status", "-sb"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=1.2,
            stdin=subprocess.DEVNULL,
        )
        if gp.returncode == 0 and gp.stdout.strip():
            glines = gp.stdout.strip().splitlines()
            git_summary = "\n".join(glines[:6])[:220]
            if len(glines) > 6:
                git_summary += f"\n... (+{len(glines) - 6})"
    except Exception:
        pass

    pmd = rp / "PROJECT.md"
    pmd_summary = ""
    if pmd.is_file():
        try:
            pmd_summary = pmd.read_text(encoding="utf-8", errors="replace").strip()[:220]
        except Exception:
            pass

    mem_p = rp / ".scratch" / "MEMORY.md"
    mem_txt = ""
    if mem_p.is_file():
        try:
            raw_m = mem_p.read_text(encoding="utf-8", errors="replace").strip()
            mem_txt = ("..." + raw_m[-300:]) if len(raw_m) > 300 else raw_m
        except Exception:
            pass

    active_bgs = []
    for k, v in list(_BG.items()):
        if not v.get("internal") and v.get("proj_dir") == str(rp) and _bg_is_running(v):
            active_bgs.append(
                {
                    "name": v.get("display_name") or k,
                    "elapsed_sec": round(now - float(v.get("started_at", now)), 1),
                    "cmd": str(v.get("cmd", ""))[:60],
                }
            )
            if len(active_bgs) >= 5:
                break

    top_entries: list[str] = []
    try:
        for c in sorted(rp.iterdir(), key=lambda x: (not x.is_dir(), x.name)):
            if c.name == ".DS_Store":
                continue
            top_entries.append(f"{c.name}/" if c.is_dir() else c.name)
            if len(top_entries) >= 12:
                break
    except Exception:
        pass

    ctx: dict[str, Any] = {
        "project": project or rp.name,
        "project_dir": str(rp),
        "top_entries": top_entries,
    }
    if git_summary:
        ctx["git_status"] = git_summary
    if pmd_summary:
        ctx["project_md_summary"] = pmd_summary
    if mem_txt:
        ctx["memory_md"] = mem_txt
    else:
        ctx["memory_hint"] = "Use fs(action='memory_write'|'memory_search'|'memory_index') for project memory."
    if active_bgs:
        ctx["active_bg_jobs"] = active_bgs

    # Keep total serialized _project_context concise (<= ~1,000 chars).
    if len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))) > 1_000:
        for field, cap in (("memory_md", 180), ("project_md_summary", 140), ("git_status", 140)):
            val = ctx.get(field)
            if isinstance(val, str) and len(val) > cap:
                ctx[field] = val[: cap - 3] + "..."
        if len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))) > 1_000 and len(top_entries) > 8:
            ctx["top_entries"] = top_entries[:8]
    return ctx
