"""Project resolution, external changes, first-call context and events."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from core.audit import _audit, _redact_text
from core.jobs import _BG_REG_LOCK, _bg_is_running
from core.memory import canonical_project_slug
from core.projects import (
    ProjectFuzzyMatchError,
    _is_isolated_temp_workspace,
    detect_git_info,
    discover_project_instructions,
    ensure_scratch_git_excluded,
    find_close_ghost_matches,
    get_project,
    get_project_todos_summary,
    register_workspace_dir,
    resolve_registered_project,
)
from core.runtime import (
    _AGENT_FILE_HASHES,
    _AGENT_FILE_MTIMES,
    _BG,
    _CHANNEL_CTX,
    _CP_LOCK,
    _NOTIFIED_EXT_MTIMES,
    WORKSPACES_ROOT,
    current_caller_id,
    parse_channel,
)


def _resolve_project_dir(project: str, auto_create: bool = True) -> Path | None:
    if not project or not project.strip():
        return None
    slug = project.strip().strip("/")
    if ".." in Path(slug).parts:
        raise ValueError(f"Invalid project slug: {project}")

    # 1. Exact hit in unified projects_registry (supports external repos like ~/Projects/*)
    reg = get_project(slug, exact_only=True)
    if reg is not None:
        reg_p = Path(str(reg["root_path"]))
        if reg_p.is_dir():
            real = reg_p.resolve()
            ensure_scratch_git_excluded(real)
            if auto_create:
                (real / ".scratch").mkdir(parents=True, exist_ok=True)
            return real

    if auto_create:
        for sub in ("projects", "ops", "inbox", "links"):
            (WORKSPACES_ROOT / sub).mkdir(parents=True, exist_ok=True)

    # 2. Legacy explicit zone prefixes under WORKSPACES_ROOT
    if slug.startswith(("projects/", "inbox/", "ops/", "links/")):
        cand = WORKSPACES_ROOT / slug
        if cand.exists():
            real = cand.resolve()
            ensure_scratch_git_excluded(real)
            if auto_create:
                (real / ".scratch").mkdir(parents=True, exist_ok=True)
            return real
        # Before creating or giving up on projects/<slug>, check lazy scan for external match
        if slug.startswith("projects/"):
            lazy = resolve_registered_project(slug, allow_lazy_scan=True)
            if lazy.get("match_type") in ("exact", "case_insensitive") and lazy.get("project"):
                lp = Path(str(lazy["project"]["root_path"]))
                if lp.is_dir():
                    real = lp.resolve()
                    ensure_scratch_git_excluded(real)
                    if auto_create:
                        (real / ".scratch").mkdir(parents=True, exist_ok=True)
                    return real
        if not auto_create:
            return cand.resolve()
        if auto_create and slug.startswith(("projects/", "inbox/")):
            if slug.startswith("projects/"):
                close = find_close_ghost_matches(slug, threshold=0.78)
                if close:
                    raise ProjectFuzzyMatchError(slug, close)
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
            real = cand.resolve()
            register_workspace_dir(
                real,
                slug,
                source="inbox" if slug.startswith("inbox/") else "workspace",
                allow_temp=_is_isolated_temp_workspace(real),
            )
            return real

    # 3. Direct zone lookup under WORKSPACES_ROOT/{projects,ops,links,inbox}
    for zone in ("projects", "ops", "links", "inbox"):
        cand = WORKSPACES_ROOT / zone / slug
        if cand.exists():
            real = cand.resolve()
            ensure_scratch_git_excluded(real)
            if auto_create:
                (real / ".scratch").mkdir(parents=True, exist_ok=True)
            return real

    # 4. Lazy 1-level scan refresh on miss -> exact or case-insensitive match
    lazy = resolve_registered_project(slug, allow_lazy_scan=True)
    if lazy.get("match_type") in ("exact", "case_insensitive") and lazy.get("project"):
        lp = Path(str(lazy["project"]["root_path"]))
        if lp.is_dir():
            real = lp.resolve()
            ensure_scratch_git_excluded(real)
            if auto_create:
                (real / ".scratch").mkdir(parents=True, exist_ok=True)
            return real

    # 5. Fuzzy ghost-creation guard when auto_create=True
    if auto_create and not slug.startswith("inbox/"):
        close = find_close_ghost_matches(slug, threshold=0.78)
        if close:
            raise ProjectFuzzyMatchError(slug, close)

    cand = WORKSPACES_ROOT / "projects" / slug
    if auto_create:
        for d in ("src", "assets", "outputs", ".scratch"):
            (cand / d).mkdir(parents=True, exist_ok=True)
        if not (cand / "PROJECT.md").exists():
            (cand / "PROJECT.md").write_text(
                f"# {slug}\n\n- Created: {time.strftime('%Y-%m-%d %H:%M:%S')}\n- Layout: `src/` | `assets/` | `outputs/` | `.scratch/`\n",
                encoding="utf-8",
            )
        real = cand.resolve()
        register_workspace_dir(real, slug, source="workspace", allow_temp=_is_isolated_temp_workspace(real))
        return real
    return cand.resolve()


def _trusted_system_runtime_roots() -> tuple[Path, ...]:
    raw_roots = (
        Path("/opt/homebrew"),
        Path.home() / ".local" / "share" / "uv",
        Path("/Library/Frameworks/Python.framework"),
        Path("/usr/bin"),
        Path("/usr/local"),
        Path("/Applications/Xcode.app"),
        Path("/System/Library"),
    )
    out: list[Path] = []
    seen: set[str] = set()
    for root in raw_roots:
        for cand in (root,):
            s = str(cand)
            if s not in seen:
                seen.add(s)
                out.append(cand)
            try:
                rr = cand.resolve()
                rs = str(rr)
                if rs not in seen:
                    seen.add(rs)
                    out.append(rr)
            except OSError:
                pass
    return tuple(out)


def _is_venv_or_node_bin_rel(rel_parts: tuple[str, ...], pd: Path) -> bool:
    if not rel_parts:
        return False
    match_idx: int | None = None
    for idx, part in enumerate(rel_parts):
        if part in (".venv", "venv"):
            match_idx = idx
            break
        if part == ".work" and idx + 1 < len(rel_parts) and rel_parts[idx + 1] == "venv":
            match_idx = idx
            break
        if part == "node_modules" and idx + 1 < len(rel_parts) and rel_parts[idx + 1] == ".bin":
            match_idx = idx
            break
    if match_idx is None:
        return False
    if match_idx > 0:
        prefix_dir = pd.joinpath(*rel_parts[:match_idx])
        try:
            pr = prefix_dir.resolve()
        except OSError:
            return False
        if pr != pd and pd not in pr.parents:
            return False
    return True


def _lexical_rel_to_project(lex: Path, pd: Path) -> tuple[str, ...] | None:
    try:
        return lex.relative_to(pd).parts
    except ValueError:
        for anc in lex.parents:
            try:
                if anc.resolve() == pd:
                    return lex.relative_to(anc).parts
            except OSError:
                continue
    return None


def _is_trusted_project_venv_symlink(target_path: Path, proj_dir: Path | None) -> bool:
    """Allow symlinks lexically inside project .venv/.work/venv/venv/node_modules/.bin pointing to trusted runtimes."""
    if proj_dir is None:
        return False
    try:
        pd = proj_dir.resolve()
    except OSError:
        return False
    lex = Path(os.path.abspath(os.path.expanduser(str(target_path))))
    rel_parts = _lexical_rel_to_project(lex, pd)
    if not rel_parts or not _is_venv_or_node_bin_rel(rel_parts, pd):
        return False
    try:
        tp = lex.resolve()
    except OSError:
        return False
    if tp == pd or pd in tp.parents:
        return True
    for root in _trusted_system_runtime_roots():
        if tp == root or root in tp.parents:
            return True
    return False


def _resolve_scoped_path(raw_path: str, proj_dir: Path | None) -> Path:
    if not raw_path or not raw_path.strip():
        return proj_dir if proj_dir is not None else Path.home()
    expanded = os.path.expanduser(raw_path.strip())
    if not os.path.isabs(expanded):
        base = proj_dir if proj_dir is not None else Path.home()
        lex = Path(os.path.abspath(str(base / expanded)))
    else:
        lex = Path(os.path.abspath(expanded))
    if proj_dir is not None and _is_trusted_project_venv_symlink(lex, proj_dir):
        pd = proj_dir.resolve()
        rel_parts = _lexical_rel_to_project(lex, pd)
        if rel_parts:
            return pd.joinpath(*rel_parts)
    return lex.resolve()


_EVENT_LOCK = threading.Lock()
_PROJECT_EVENTS: dict[str, list[dict[str, Any]]] = {}
_EVENT_SEQ: int = 0
_EVENT_RING_CAP = 256
_EVENT_CURSORS: OrderedDict[tuple[str, str], int] = OrderedDict()
_EVENT_CURSOR_MAX = 2048
_EVENT_AUDIT_THROTTLE_SEC = 3.0
_EVENT_AUDIT_LAST_TS: OrderedDict[tuple[str, str], float] = OrderedDict()
_EVENT_AUDIT_MAX = 512
_BOOTSTRAPPED_PROJECTS: dict[str, float] = {}
_LAST_PROJ_SCAN_NS: dict[str, int] = {}
_PROJECT_CONTEXT_TTL_SEC = 1800.0
_CLOUD_PROJECT_CONTEXT_TTL_SEC = 15.0


def _proj_event_key(proj_dir: Path | None) -> str:
    return str(proj_dir.resolve()) if proj_dir is not None else "__global__"


def _push_project_event(
    proj_key: str,
    kind: str,
    summary: str,
    *,
    audit: bool = False,
    **extra: Any,
) -> None:
    global _EVENT_SEQ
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
    should_audit = False
    with _EVENT_LOCK:
        _EVENT_SEQ += 1
        ev["id"] = _EVENT_SEQ
        bucket = _PROJECT_EVENTS.setdefault(pkey, [])
        bucket.append(ev)
        if len(bucket) > _EVENT_RING_CAP:
            del bucket[:-_EVENT_RING_CAP]
        if audit:
            audit_key = (pkey, kind)
            now_mono = time.monotonic()
            throttle = float(_EVENT_AUDIT_THROTTLE_SEC or 0.0)
            last_mono = _EVENT_AUDIT_LAST_TS.get(audit_key)
            if throttle <= 0.0 or last_mono is None or (now_mono - last_mono) >= throttle:
                _EVENT_AUDIT_LAST_TS[audit_key] = now_mono
                _EVENT_AUDIT_LAST_TS.move_to_end(audit_key)
                while len(_EVENT_AUDIT_LAST_TS) > _EVENT_AUDIT_MAX:
                    _EVENT_AUDIT_LAST_TS.popitem(last=False)
                should_audit = True
    if should_audit:
        _audit(f"event.{kind}", summary, project_key=pkey)


def _resolve_event_caller(caller: str | None) -> str:
    if caller is None:
        return current_caller_id()
    text = str(caller).strip()
    if not text:
        return current_caller_id()
    if ":" in text:
        base, aid = parse_channel(text)
        return f"{base}:{aid}" if aid else base
    return text


def _drain_project_events(
    proj_dir: Path | None,
    allow_outside: bool,
    caller: str | None = None,
) -> list[dict[str, Any]]:
    global _EVENT_SEQ
    keys: list[str] = []
    if proj_dir is not None:
        keys.append(_proj_event_key(proj_dir))
    if allow_outside or proj_dir is None:
        if "__global__" not in keys:
            keys.append("__global__")
    caller_id = _resolve_event_caller(caller)
    drained: list[dict[str, Any]] = []
    with _EVENT_LOCK:
        for k in keys:
            cursor_key = (caller_id, k)
            if cursor_key in _EVENT_CURSORS:
                last_seen = _EVENT_CURSORS[cursor_key]
                _EVENT_CURSORS.move_to_end(cursor_key)
            else:
                last_seen = 0
            bucket = _PROJECT_EVENTS.get(k)
            if not bucket:
                continue
            for ev in bucket:
                ev_id = int(ev.get("id") or 0)
                if ev_id <= 0:
                    _EVENT_SEQ += 1
                    ev["id"] = _EVENT_SEQ
            unseen: list[dict[str, Any]] = []
            max_id = last_seen
            first_ev = bucket[0]
            first_id = int(first_ev.get("id") or 0)
            if last_seen > 0 and first_id > last_seen + 1:
                first_epoch_ms = int(first_ev.get("epoch_ms") or int(time.time() * 1000))
                unseen.append(
                    {
                        "id": last_seen + 1,
                        "ts": str(first_ev.get("ts") or time.strftime("%H:%M:%S")),
                        "epoch_ms": first_epoch_ms,
                        "kind": "events_truncated",
                        "summary": "earlier events evicted from ring",
                        "last_seen_id": last_seen,
                        "first_available_id": first_id,
                        "dropped_count": first_id - last_seen - 1,
                    }
                )
            for ev in bucket:
                ev_id = int(ev["id"])
                if ev_id > last_seen:
                    unseen.append(dict(ev))
                    if ev_id > max_id:
                        max_id = ev_id
            if unseen:
                _EVENT_CURSORS[cursor_key] = max_id
                _EVENT_CURSORS.move_to_end(cursor_key)
                drained.extend(unseen)
        while len(_EVENT_CURSORS) > _EVENT_CURSOR_MAX:
            _EVENT_CURSORS.popitem(last=False)
    drained.sort(key=lambda x: (int(x.get("epoch_ms", 0)), int(x.get("id", 0))))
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

    with _BG_REG_LOCK:
        bg_vals = list(_BG.values())
    has_running_bg = any(not v.get("internal") and v.get("proj_dir") == pkey and _bg_is_running(v) for v in bg_vals)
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


def reset_project_context_ttl(channel: str | None = None, *, proj_dir: str | Path | None = None) -> int:
    """Clear _BOOTSTRAPPED_PROJECTS entries for channel (scoped to proj_dir when given) so next call re-injects _project_context."""
    raw_ch = channel if channel is not None else (_CHANNEL_CTX.get() or "local")
    base_ch = str(raw_ch or "local").split(":", 1)[0]
    prefix = f"{base_ch}::"
    exact_key: str | None = None
    if proj_dir:
        try:
            exact_key = f"{base_ch}::{Path(proj_dir).expanduser().resolve()}"
        except OSError:
            exact_key = f"{base_ch}::{proj_dir}"
    removed = 0
    with _EVENT_LOCK:
        if exact_key is not None:
            if _BOOTSTRAPPED_PROJECTS.pop(exact_key, None) is not None:
                removed += 1
        else:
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
    ttl = _CLOUD_PROJECT_CONTEXT_TTL_SEC if base_ch == "cloud" else _PROJECT_CONTEXT_TTL_SEC
    with _EVENT_LOCK:
        last_ts = _BOOTSTRAPPED_PROJECTS.get(bkey, 0.0)
        if not force and last_ts > 0 and (now - last_ts) < ttl:
            return None
        _BOOTSTRAPPED_PROJECTS[bkey] = now

    git_info = detect_git_info(rp)
    git_summary = ""
    git_bin = shutil.which("git")
    if git_info.get("is_git") and git_bin:
        try:
            gp = subprocess.run(
                [git_bin, "-C", str(rp), "status", "-sb"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=1.2,
                stdin=subprocess.DEVNULL,
            )
            if gp.returncode == 0 and gp.stdout.strip():
                glines = gp.stdout.strip().splitlines()
                git_summary = "\n".join(glines[:6])[:200]
                if len(glines) > 6:
                    git_summary += f"\n... (+{len(glines) - 6})"
        except Exception:
            pass

    instr_file, instr_excerpt = discover_project_instructions(rp, max_excerpt=260)

    mem_p = rp / ".scratch" / "MEMORY.md"
    mem_txt = ""
    if mem_p.is_file():
        try:
            raw_m = mem_p.read_text(encoding="utf-8", errors="replace").strip()
            mem_txt = ("..." + raw_m[-260:]) if len(raw_m) > 260 else raw_m
        except Exception:
            pass

    active_bgs = []
    with _BG_REG_LOCK:
        bg_items = list(_BG.items())
    for k, v in bg_items:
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

    canon_slug = canonical_project_slug(project, rp, WORKSPACES_ROOT) or project or rp.name
    reg_rec = get_project(canon_slug)
    todo_sum = get_project_todos_summary(canon_slug, max_open=5)

    ctx: dict[str, Any] = {
        "project": canon_slug,
        "project_dir": str(rp),
        "top_entries": top_entries,
    }
    if git_info.get("branch"):
        ctx["git_branch"] = git_info["branch"]
    if git_info.get("worktree_of"):
        ctx["worktree_of"] = git_info["worktree_of"]
    if git_summary:
        ctx["git_status"] = git_summary
    if instr_file:
        ctx["instructions_file"] = instr_file
        # Only inline structured JSON config; avoid embedding raw markdown LLM prompts in tainted tool outputs.
        if instr_excerpt and instr_file == ".fast-host.json":
            ctx["instructions_excerpt"] = instr_excerpt
    if todo_sum.get("open") or todo_sum.get("done_count"):
        ctx["open_todos"] = todo_sum["open"]
        ctx["done_count"] = todo_sum["done_count"]
    if reg_rec:
        recent_files = reg_rec.get("recent_files") or []
        if recent_files:
            ctx["recent_files"] = recent_files[:5]
        lv = reg_rec.get("last_verify")
        if isinstance(lv, dict):
            status_lbl = "PASS" if lv.get("ok") else "FAIL"
            kind_lbl = f"({lv['kind']}) " if lv.get("kind") else ""
            ctx["last_verify"] = f"{status_lbl} {kind_lbl}{lv.get('summary', '')}".strip()[:120]
        elif isinstance(lv, str) and lv.strip():
            ctx["last_verify"] = lv.strip()[:120]
    if mem_txt:
        ctx["memory_md"] = mem_txt
    else:
        ctx["memory_hint"] = "Use fs(action='memory_write'|'memory_search'|'memory_index') for project memory."
    if active_bgs:
        ctx["active_bg_jobs"] = active_bgs

    # Keep total serialized _project_context strictly concise (<= 1,350 chars).
    budget = 1_350
    if len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))) > budget:
        for field, cap in (("memory_md", 160), ("instructions_excerpt", 160), ("git_status", 120)):
            val = ctx.get(field)
            if isinstance(val, str) and len(val) > cap:
                ctx[field] = val[: cap - 3] + "..."
        if len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))) > budget and len(top_entries) > 8:
            ctx["top_entries"] = top_entries[:8]
        if len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))) > budget and isinstance(ctx.get("open_todos"), list):
            ctx["open_todos"] = [
                {"id": t["id"], "status": t["status"], "title": str(t.get("title", ""))[:40]}
                for t in ctx["open_todos"][:3]
            ]
        if len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))) > budget and isinstance(ctx.get("recent_files"), list):
            ctx["recent_files"] = ctx["recent_files"][:3]
        if len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))) > budget:
            for field in ("memory_hint", "git_status", "memory_md", "instructions_excerpt"):
                if field in ctx and len(json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))) > budget:
                    ctx.pop(field, None)
    return ctx
